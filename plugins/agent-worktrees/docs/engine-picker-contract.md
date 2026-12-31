# The engine ↔ Picker `--json` contract

The interactive front-end (the **Worktree Manager**'s Picker) reaches the
`agent-worktrees` engine across a process boundary: its machine-readable CLI
verbs (`<project> <verb> --json`) or the optional authenticated resident read
contract below, never `import agent_worktrees`. That boundary keeps the coupling
one-way and dependency-free (the Picker owns no worktree logic or state), and
keeps the TUI framework (Textual) entirely out of the plugin engine.

The independent optional [current-head agenda contract](worktree-agendas.md)
uses the same resident owner and process boundary, not fields added to roster
rows or a dependency on a planning runtime.

The provider-first [repository authentication inspection](repository-authentication.md)
has a separate version-1 response and package-data support declaration bound to
the selected immutable runtime. It is optional and is not part of registration,
preference catalog reads or the resident worktree feed.

Ordinary CLI JSON lists wait up to 60 seconds (`WAIT_TIMEOUT`) for a usable
current resident publication before emitting a response. Cold owner startup,
temporary publication contention and short transport timeouts remain internal
wait states up to that limit; if the limit elapses without a current
publication, the CLI exits 1 with a terminal JSON error naming the last
observed reason instead of polling indefinitely (callers may still enforce a
shorter timeout or cancel earlier). The existing protocol, authentication and
finite per-operation transport bounds are unchanged. Non-bootstrap
`--stream --follow` callers likewise wait before their first atomic publication;
after that publication their existing disconnect/timeout contract applies.
Explicit saved-preview bootstrap and bounded internal read APIs remain separate
and never identify advisory rows as current.

## Optional resident Picker bootstrap

The elected monitor advertises `picker-bootstrap-v1` on its existing control
endpoint. Action `picker-bootstrap` accepts `contract_version: 1`, an explicit
`project`, absolute invocation `cwd`, Boolean `default_live`, and optional
provider selection (`provider`, `providers_dir`). It resolves fresh layered
project policy, including headless behavior, without changing the daemon's
active project. Committed configuration candidates share one binary Git batch
per resolved branch, preserving ordered precedence, empty-file semantics and
fresh ref selection without a cross-request policy cache. A failed or malformed
batch retains the bounded presence/ordered-read fallback and its original total
resolution budget. The configured execution-space identity is validated before
any handoff; invalid identity returns an explicit unavailable response.
Workspace metadata reads one Git administration entry and one
exact tracking record; it never reconstructs the roster in a request handler.
The result carries `ok`, `contract_version`, resident `generation`,
`runtime_root`, the existing version-1 `bootstrap` payload and
`manager_command` plus the selected `provider`. Bootstrap includes the optional project configuration
scalars. For an application-layout Manager, `manager_application_root` is the
root the monitor verified for that command, and any `manager_session` uses
that same root. Legacy Manager and other providers do not require this
application field. The front door falls back to ordinary discovery if the
provider or application binding differs or an older monitor omits the identity.
A headless result offers no Manager command.

A control-plane provider may explicitly advertise
`resident_picker: {"version": 1, "command": ["<qualified-provider>", "..."]}`.
The command is provider-owned, not a guessed runtime or PATH lookup. The
Manager's installer publishes its own binstub with `--resident-picker`.
An exact `--project NAME` bare TTY entry can request this bootstrap before
importing the ordinary CLI dispatcher. The optional bootstrap RPC has one total
one-second communication budget and uses the existing owner token without creating it.
Missing capability, unavailable bootstrap, invalid installation context,
headless/non-TTY invocation and an explicit engine override retain the
ordinary front door. Once an advertised provider starts, its real exit result
is preserved under the existing caller-owned process lifetime.

The inherited bootstrap and exact engine argv are consumed by the provider,
not propagated as ambient instructions. Only the accepted project and engine
binding can select the local resident socket path. The Manager reads its
existing token and capability before subscribing to `worktrees-feed`; remote,
provider-exec and compatibility sources retain their CLI contracts. Socket
frames enter the same atomic receiver as CLI frames. Authentication,
capability and live-peer timeout failures are terminal; transport loss retains
the existing cancellable reconnect behavior and explicitly stale last-good
rows. Health and initial admission share one startup budget; begin/update
transactions retain two-second deadlines and idle progress retains five-second
deadlines. Cancellation closes the socket rather than leaving a relay child.

This read transport does not make a cold UI process resident or certify its
two-second native launch budget. Framework imports, visible/input-ready paint
and current-row delivery remain separately measured boundaries.

### Optional provider-owned terminal session

A provider can add `session: {"version": 1, "root": "<absolute-provider-root>"}`
inside `resident_picker`. The authenticated bootstrap forwards this as
`manager_session`. This is an optional attachment contract, not a worktree
reader or permission to provision a service.

The existing engine front door reads only the provider's active loopback route
and existing token, then requests `picker-session-v1` with the fresh bootstrap,
exact engine argv, selected provider generation and invocation context.
Manager admits a matching bounded single-use UI context or declines so the
ordinary command can run. Missing tokens are never created by this read path;
previous routes and arbitrary same-named executables are not substituted.
Per-launch trace identity is carried separately from reusable environment
scope, so a new launch ID does not make an otherwise matching spare foreign.

An admitted response carries a scoped session directory and exact provider-owned
attachment and completion argv. The existing engine process attaches its real
terminal directly; it does not start another Python front door before the UI
is visible. Manager's retained runtime consumes the completed decision afterward.
It revalidates project, engine, original handoff and provider root, and claims
the result once before executing an action. Interrupted or invalid admitted
sessions fail visibly rather than opening a second cold UI or replaying an
action. The provider owns mux identity, cancellation, bounded result retention,
drain and runtime lifetime; the engine owns no Textual or mux implementation.

Completion uses `agent_procutil.interactive.run_interactive` only after
attachment returns. Windows retains its real console streams and a required
Job. Linux/macOS completion uses a dedicated owned session and PTY relay,
with input/resize/suspend handling and inherited redirected non-TTY streams.
Its completion terminal-device identity changes; the UI attachment path does
not. Every ordinary job group in that private session settles before return,
including shell-created groups after interruption or caller death; explicitly
detached
managed workloads keep their existing lifecycle. This does not add another
interpreter to the pre-paint attachment path.

Each UI has independent process-local bindings. The Manager resident retains
one initialized spare and at most four active UI processes, not a shared
Textual application serving unrelated terminals. Optional housekeeping, pivots
and background peer probes wait for local feed settlement, with a two-second
escape and cancellation; explicit remote navigation remains demand-driven.
No project-bound feed is retained before fresh launch admission. This facility
does not itself qualify native first-frame, input or current-row budgets.
The UI continues checking its resident owner's process birth after binding.
Owner loss, identity replacement or explicit cancellation exits through normal
Textual teardown (including loader cancellation) and cannot publish a launch
decision from that retired lifetime.

## Explicit paired worktree Sync

### Optional Sync progress producer

The version-1 `agent-worktrees.sync-progress` declaration is packaged as
`agent_worktrees/sync-progress-v1.json` in the selected runtime. A caller that
has qualified that exact runtime may opt into `sync --json --stream`, with the
same worktree selection and optional `--paired` behavior. `--stream` without
`--json` refuses before configuration or synchronization. Existing text and
single-document JSON invocations are unchanged.
Sync option names are exact: abbreviated spellings such as `--str` are rejected
before synchronization.

The opt-in emits flushed D4 NDJSON: `{"type":"progress","pct":null,"msg":"..."}`
at real operation stages, including owner-emitted waiting updates during
long nested work. Percentages are indeterminate rather than estimates.
A terminal `done` or `error` frame carries `message` and the complete original
versioned JSON object in `result`, using the same canonical formatter as ordinary
JSON output. Paired member outcomes, preparation state and failure
detail are not replaced with the latest message. Stream success follows actual
Sync completion; a blocked single repository is an error even where the legacy
JSON command's exit code alone was not a success predicate.

Invalid or ambiguous worktree selectors produce a terminal error with
`reason: "worktree-id-rejected"`, the original diagnostic in `detail`, and
`outcome: "not-started"`. If a later batch item raises, the terminal result
retains earlier completed entries and identifies the interrupted item with
`reason: "sync-interrupted"` and `outcome: "unknown"`. No `updated` value is
invented for that item, later items are not started, and successful earlier
mutations are not claimed rolled back. Ordinary non-streamed exception handling
is unchanged.
Ordinary preflight exceptions, including malformed tracking documents, also
produce a terminal error. Frames use the shared unbuffered, single-attempt stdout
writer. Unconfirmed stdout writes are never retried; loss
of a complete terminal frame remains an unknown observation, not replay authority.

The producer does not add cancellation, rollback, retry or a progress store.
The [Manager's local consumer](../../../worktree-manager/README.md#explicit-sync-progress)
qualifies the exact selected interpreter's declaration before opting in,
retains the complete result and observes communication separately from its
finite execution budget. Remote Sync retains its existing JSON path. Readers
must preserve unknown outcomes after missing terminal output and select the
legacy baseline before effects when support is absent, never replay a started
Sync after removing an optional flag. Every target update is communication
evidence; consumer silence and execution budgets remain independent.

### Paired synchronization semantics

The original `sync --worktree-id <id> --json` contract remains a
single-repository fast-forward. Optional `--paired` requests both registered
worktree members followed by local plugin/instruction preparation. Picker Sync
uses this form locally and over SSH. Its strict parser is a pre-effect version
fence, like the launch-attempt fence below: an older selected receiver rejects
the optional operation before checkout mutation. The caller reports that
incompatibility and never strips the flag or replays the older operation.
Expand receivers before migrating consumers; provider rollback makes paired
Sync unavailable without disabling Open/Resume or the original CLI Sync.

The receiving owner validates the actual registered pair and each member's
native mutation authority, holds both existing launch-admission leases, and
fetches/inspects both repositories before advancing either. Cached upstream
refs do not establish freshness when a configured remote is unavailable. Raw
Git failure states are checked before tracking-status display overrides.
A failed fetch,
live session, dirty/ahead checkout, unavailable pair or failed fast-forward
withholds composition. Anchor pairs are not two writable task worktrees.
Only after both worktree members are current does the native owner compose the
pair and prepare local instructions in the harness project's context, restoring
the invoking project's context afterward. No machine-wide installation runs.
Both synchronization targets are reloaded before composition. A fetched change
to either anchor, remote or default branch reports `pair-sync-policy-changed`
and requires another Sync against the new policy, retaining partial Git results
without writing plugins.
Unpaired worktrees retain their original single-repository fast-forward.
An incomplete binding with either pairing identifier still takes paired
validation; it never silently downgrades to a single-repository success.
Paired fetches explicitly refresh each configured default branch, independently
of a remote's narrow fetch refspec. A deleted target fails the fetch rather than
reusing a stale tracking ref.

Paired results add `ok`, `pair_results` and `plugins` (`ready`, `skipped` or `failed`) to
the existing JSON envelope. `ok: false` is a failed operation, even if a nested
member result records earlier Git progress. The CLI returns nonzero for a
paired failure. It neither rolls back successful Git progress nor discards
local work. Callers must not infer complete paired preparation from an
`updated` field alone. Picker progress retains the cause and individual member
outcomes so a blocked sibling and partial Git progress remain visible.

## Repository hosting admission

The read-only [`agent-policy check`](repository-agent-policy.md) API is
project-independent and reads the explicit `--path`, including denied or
unadopted repositories. Policy version 1 is distinct from launch transport
versions. It returns the policy provenance and `allowed: true`, or nonzero JSON
`version`, `code`, `error`. A successful negative-policy check is not adoption
or launch permission.

Copilot launch planning and receiving launch paths enforce repository policy
internally, without a hosting-policy flag. Manager and SSH forwarding must not
inject such a flag into source or inspection commands. Required owner policy
checks and versioned seed/admission contracts refuse unsupported receivers
before launch effects. Source-only `create` omits
optional launch planning and returns no `launch` member.

Before effectful resolution, Manager probes the selected engine's existing
read-only owner-policy contract. Local resolution requires actual admission;
for a remote target, the local report establishes engine support only and does
not substitute the policy of a local namesake for the receiving host's check.
Compatibility retries recheck the selected owner before another resolution.
Remote launch handoffs check that receiver before executing the ordinary
command. Structured prompt preparation checks before its first admission call,
and the returned launcher checks again before execution. Ordinary inspection,
request-status and retirement commands receive no launch gate.

## Launch-attempt resolution receipts

Journaled Manager actions send `--launch-attempt-id <32-lowercase-hex>` and
`--require-launch-attempt` for explicit local or SSH New, Resume, Open, Bare
Resume and base plans. The latter is a parser-level capability fence: an old
receiver refuses it before resolution effects, with no capability-stripping
retry. Preview, implicit-picker and status-only uses refuse. Without this new
fence, the older attempt-ID option retains its remote-native-prompt-only
contract.

Each ordinary resolver invocation durably records `resolution-requested`
through the existing tracking-write owner before entering resolution. Its
returned plan adds `launch_attempt_id` and a version-1
`launch_attempt_receipt`: a fresh `operation_id`, `phase`, and the returned
`worktree_id`, `seed_id` and `request_id` when present. The same attempt's local
re-resolve and SSH target hop get distinct operation IDs; neither uses the
attempt as a creation retry key. The Manager validates this receipt before
executing or delegating the plan, and both second hops retain the ID and fence.

Prompt-free receipts live under the resolving machine's external project
tracking directory, `launch-attempts/<attempt-id>/<operation-id>.json`. They
retain only timestamps, fixed phases, exit codes and correlation IDs, never
commands, prompts, options, paths or arbitrary exception text. Each atomic,
flushed file contains at most an initial and final event. Reads do not create
or repair state. Initial-write failure prevents resolution; an unconfirmed
terminal write withholds the plan without repeating resolution. A crash may
leave only the initial event, which is unconfirmed, not successful.

`plan-ready` is preparation evidence only. A seedless remote plan is
`forwarded`, not target admission; the target writes its own receipt when its
resolver actually runs. `remote-admission-returned` correlates the separate,
verified target request receipt described below. Structured target admission
uses that existing durable version-2 receipt and requires a non-null attempt
when the new fence is present. No resolution receipt proves process start,
native conversation identity, prompt acceptance or retry eligibility. Native
acceptance integration, interactive history and sweeps remain separate work.

The explicit source integration lane is
`python tools/run-plugin-tests.py agent-worktrees --test-file tests/native/test_launch_attempt_native.py`.
It checks actual daemon transport and process loss after the initial receipt.
The default unit portfolio excludes that lane; neither lane proves installed
Copilot conversation or prompt acceptance.

### Deferred execution observations

Before publishing a journaled plan, the resolver places its attempt and exact
resolution-operation IDs in the existing deferred command's private wrapper
arguments. Resolution does not set ambient session environment or use a
per-worktree "current attempt" pointer. Each executing wrapper gets a distinct
execution-operation ID, with an explicit parent ID for a cooperative setup's
backend wrapper. Concurrent launches cannot inherit another attempt merely
because they share a worktree.

The existing tracking-write owner retains prompt-free
`worktree-launch-execution` version-2 files alongside resolution receipts as
`launch-attempts/<attempt-id>/<execution-id>.execution.json`. Each is bounded
to 16 KiB and four events: `execution-requested`, optional `seed-claimed`,
optional `process-spawned`, and `execution-returned` or `unknown`.
The subject binds the resolution ID, parent execution ID, observed worktree ID
and its creation nonce when available. Initial persistence precedes seed claim,
setup or process execution. Initial failure refuses the command. An unconfirmed
post-effect observation is reported, but never repeats a spawn or skips the
existing seed-settlement and process-wait ownership.
An interrupted post-effect receipt write or process-identity probe is likewise
unconfirmed, not permission to unwind past an already-started child. Interrupted
seed settlement retains its existing uncertainty fence while child waiting
continues.
Version 2 also records the native execution epoch when the existing Linux/WSL
source owner can qualify it. Unsupported platforms/environments retain a null
epoch; version-1 receipts remain readable but cannot qualify native association.
The execution-write verb advertises version 2 so an older resident cannot
silently accept a subject it cannot retain.

Each write rechecks the advertised verb/version. A published incompatible
endpoint with a confirmed live PID/birth owner is not a starting monitor:
the client skips boot and polling and uses the same locked direct fallback.
Missing, dead, reused or unconfirmed publishers keep ordinary boot handling.
An incompatible endpoint is never sent a request, and ambiguous sent writes
are never replayed.

`seed-claimed` records only the saved seed and handoff IDs: ownership was taken,
not necessarily delivered. A later proven spawn failure can restore that seed.
`process-spawned` records only the OS PID, process-birth token when readable,
and `launcher-command` or `backend-command`. A missing birth token remains
unknown identity, not permission to inspect or terminate a reused PID.
The latter boundary means the configured backend command was passed to
`Popen`, not that Copilot opened a conversation or accepted its first turn.
`execution-returned` records the launch routine's result before the final
audit acknowledgement, the separately observed child exit code when a wait
completed, and whether an earlier receipt was unconfirmed. Final audit
uncertainty can itself make the helper return 3 even when the routine returned
0. None is an acceptance verdict. Crash loss leaves incomplete history; it
never manufactures success or grants automatic replay.

Record-backed seedless/custom launchers expose only the wrapper process unless
their backend boundary supplies its own evidence. Base plans without a record
retain resolution evidence only. Interactive Manager history, retention, sweeps and
accepted-turn evidence remain separate work. In particular,
the optional resident prompt-receipt adapter's missing qualified backend is
unavailable, not evidence that a prompt was absent or accepted.

### Read-only launch-attempt inspection

`<project> launch-attempts <attempt-id> --json [--limit 1..100] [--after <cursor>]`
returns `worktree-launch-attempt-inspection` version 1 for this machine's local
project tracking directory. It does not resolve a launch, contact a target,
read seed text, boot a monitor or mutate state. Manager consumes it over the
existing CLI process boundary, not by importing the plugin.

The envelope binds `attempt_id` and `scope: local-project`, with `receipts`,
`admissions`, `errors`, `has_more`, `next_after` and
`prompt_acceptance: unknown`. Receipt rows identify their `source`
(`resolution`, `execution`, or `native`), exact `operation_id` and validated
`evidence`. Native evidence uses the historical identity/epoch/ancestry join,
not a new liveness probe or prompt-acceptance inference. Missing, corrupt,
oversized or indirect sources report fixed error codes without echoing bytes.

The reader visits one exact attempt directory, at most 1001 directory entries,
and at most 100 receipt rows per page. Each file retains its owner's 16 KiB
budget. An over-budget directory returns an explicit error with no arbitrary
partial listing. Names are ordered lexically; when `has_more` is true, pass
`next_after` unchanged as `--after`. Pagination is a live read, not a frozen
snapshot: late writes may require a fresh first page. Files are never repaired.

Up to 16 distinct admission references (explicit `--request-id` hints plus IDs
from the current resolution-receipt page) can add projected target-admission
evidence, only when the stored version-2 receipt binds the same attempt.
Excess references produce an explicit error rather than unbounded reads.
The projection excludes fingerprints, allocation paths and arbitrary fields.
`admission_accepted` means request admission, not accepted Copilot input.
Historical inspection does not require the checkout still to exist and does
not read pending seed state. Missing references remain per-source errors.
No envelope or individual event authorizes replay or claims whole-attempt
success; absence of receipts and incomplete pages remain unknown.

The explicit source lane
`python tools/run-plugin-tests.py agent-worktrees --test-file tests/native/test_launch_execution_native.py`
exercises real daemon/process evidence and process loss after seed claim.
Set `COPILOT_EXTENSIONS_NATIVE_WINDOWS=1` on an interactive Windows desktop to
also observe two consoleless-parent backend cycles for visible windows and
foreground changes. These are synthetic backend checks, not installed Copilot
acceptance or local/SSH same-conversation qualification.

### Original native-session observations

Only an executing backend wrapper puts its exact attempt, resolution and
execution IDs in the child-scoped `AGENT_WORKTREES_LAUNCH_EXECUTION` hint.
Parent environment is unchanged; a launcher or unjournaled wrapper clears an
inherited hint. This is correlation metadata, not a grant of native ownership,
prompt consumption or retry permission.

The original hook already transports its captured environment and bounded
process ancestry to session registration. After successful registration, the
observation path consumes that original hint and the existing source-aware
native identity; a resident never substitutes its own environment or ancestry.
The existing tracking-write owner checks the exact UUID's open hold, canonical
registered activation, worktree incarnation and execution epoch before retaining
one immutable, prompt-free `worktree-launch-native-observation` version-1 file
at `launch-attempts/<attempt-id>/<execution-id>.native.json`, capped at 16 KiB.
Identical repeats are idempotent; a changed observation is reported, not replaced.
The hook does not boot a monitor or wait for one to start. Its optional warm
write uses the registration path's 1.5-second request budget; ambiguous writes
are never replayed. The observation's sidecar lock is nonblocking. Audit
uncertainty is diagnostic and does not undo registration.

The observation may precede the parent's `process-spawned` fsync. Retaining it
independently allows the bounded read-only join to become qualified once that
exact process receipt arrives, without polling, reacquiring a session or
replaying a launch. The join requires the same attempt/resolution/execution,
worktree nonce and physical epoch, plus the backend PID/birth at or above the
qualified native holder in the original ancestry. A launcher-only boundary,
PID reuse, missing receipt or unqualified/legacy epoch stays unknown. Corrupt
or linked artifacts are errors, not an empty or successful history.

`native-session-observed` proves only that original source's session was observed
under the recorded backend process. It explicitly reports
`prompt_acceptance: unknown`; it does not prove a delivered turn, current
liveness, New/Resume parity or same-conversation installed acceptance.
Linux containers detected by their standard runtime marker or init cgroup
use a namespace-scoped execution epoch: kernel-observed PID, mount and user
namespace identities plus the host boot and namespace-init birth. The provider
requires procfs to observe the caller's own PID namespace and rechecks namespace
and init identity during capture. It does not use a copied image machine ID,
container name or caller-supplied label as identity. Missing or inaccessible
native metadata remains unqualified. Existing noncontainer Linux/WSL epoch
values are unchanged, and the original ancestor's actual open session hold is
still mandatory. This is native source support, not container/model lifecycle
acceptance or permission to retire a process.
Windows and macOS remain outside the native source owner's qualification.
The separate native source lane
`python tools/run-plugin-tests.py agent-worktrees --test-file tests/native/test_launch_native_observation_native.py`
uses a synthetic Linux/WSL open hold, an actual original-hook subprocess and the
resident write transport. It is not a real Copilot acceptance test.

## SSH launch-prompt admission

### SSH-first terminal launch

Manager reads the selected project's machine configuration and packages the
SSH alias and shell-safe ordinary target command itself. It does not call the
selected local engine, contact the target, run remote policy checks, allocate a
remote worktree or stage a prompt. Existing New/anchor/Resume, mux and staged-seed
syntax remains usable across independently updated Manager and engine versions.
No new required launch flag or compatibility RPC is sent to either engine.
The optional engine-side `resolve --json --machine ... --require-terminal-handoff`
interface remains available to callers that already use it; Manager does not
depend on that interface or retry the legacy admission path.

The in-place Picker has exited before `ssh -t -o ConnectTimeout=10` takes its
terminal. The target's project command owns creation, current policy checks,
launch preparation, durable prompt handling, mux and Copilot startup.
The complete selected options travel to that command; POSIX arguments are
quoted and PowerShell commands encoded. A physical machine plus environment
and an execution alias normalize through the existing machine-transport owner.
Registered opaque keys and SSH profile names take precedence over suffix
inference. Machine/environment context selects the SSH profile locally and is
not sent to the already-selected target.
Supported detached presentation retains its separate terminal lifetime.
Recovery fast-path arguments are refused for this packaged flow because the
legacy shell preprocessors bypass ordinary target resolution for them. Run
recovery explicitly on the target instead; normal launch options remain intact.
On Windows, the fully quoted SSH argument vector is checked against the actual
CreateProcessW UTF-16 command-line limit before spawning. Oversized input is
reported without truncation or contacting the target, not retried through a
different transport.

Foreground creation and native launch boundaries opt into completion waiting.
Tracking-write receivers advertise `tracking_write_completion_wait_version: 1`;
those requests carry JSON `deadline: null` and have no socket completion
timeout. A deadline-only receiver is never sent that request: the existing
locked same-code pre-send fallback executes instead. Background writer budgets
remain unchanged, including automatic seed cleanup outside foreground scopes.
Default foreground source fetches also wait to finish; their existing
non-terminating preparation-stage heartbeats remain visible during silence
instead of requesting a separate stream-idle timer from that process owner.
Explicit caller resource bounds and independent bounded policy observations
remain effective. Real disconnects retain unknown-outcome protections.

The [SSH-first terminal launch effort](<../../../efforts/2026/11/23 ssh-first-terminal-launch/README.md>)
records implementation and installed qualification. The existing protocol below remains
available for compatible programmatic callers and retained-request recovery.
Unknown prior outcomes must not be replayed as fresh New requests.

### Existing structured admission protocol

Without `--require-terminal-handoff`, the legacy prompted remote
`resolve --json --machine <target>` invokes the target's own
`resolve --json --launch-request-b64 <envelope>` first. The UTF-8 JSON envelope
is bounded to 7168 bytes (7 KiB, including JSON metadata) and carries a version, a 32-character hexadecimal
`request_id`, `kind` (`new` or `resume`), `worktree_id` (null for New), `text`
and Boolean `no_mux`. Version 1 remains readable for legacy callers. Native-fenced
callers use version 2, adding exactly `native_seed_required: true` and
`attempt_id` (32 lowercase hexadecimal characters, or null for an unjournaled
caller). The command must also carry `--require-native-seed`; a missing or
contradictory flag/envelope refuses before configuration or admission.
POSIX shell arguments are quoted; PowerShell commands
are encoded. Prompt text never enters the interactive SSH launch string.
Structured admission/status accepts only its protocol options, `--json`, and
the hosting-admission capability fence, the matching native-seed fence and
the optional launch-attempt fence;
ordinary resolve selectors, modifiers and positional Copilot arguments are
rejected before reading or mutating target launch state. Exactly one nonempty
protocol option is required; an empty value never enters ordinary resolve.
Nonprotocol modifiers, including `--machine`, use the same structured
launch-request error envelope and exit status 3 for both admission and status;
they never enter ordinary or remote machine resolution.

The target's existing tracking-write daemon owns admission and seed staging.
Structured admission, creation and staging require verb version 8 so older
writers cannot discard version-2 correlation. Seed stage/take retain their
existing hosting/native protocol. Older writers cannot receive a weak fallback.
The receiver checks fresh policy before
writing an admission receipt or seed.
Admission retains a text-free fingerprint and allocated worktree/intent IDs
under external tracking state. The returned receipt carries those identities,
not prompt text. Version-2 receipt and status include the persisted attempt ID
and native requirement. Replay binds those fields as well as the intent
fingerprint; an attempt ID is correlation, never permission to retry or create.
The host verifies the receipt's version, native capability and all identities.
Its remote plan exposes `launch_request_version: 2`, `launch_attempt_id` and
`native_seed_required: true`, alongside the existing request/worktree/seed IDs.
The subsequent launch selects the same worktree with
`--stage-launch-seed --seed-id <id> --require-native-seed`.
Journaled callers also retain `--require-launch-attempt` and the same attempt ID
on this hop; the structured admission hop carries the fence too.
The existing target setup and native
backend boundary perform cold checks, reservation, failed-start release and
successful handoff discard.

`resolve --json --launch-request-status <request-id>` is read-only recovery.
It returns `staged`, `handoff-unconfirmed`, `creation-incomplete`,
`admission-incomplete` or
`completed-or-superseded`, plus the allocated identities. A repeated admitted
request cannot allocate another New worktree or restore a completed/replaced
prompt. A matching durable seed is recoverable even if acceptance-receipt
publication was interrupted, but an incomplete New creation is never ready.
A machine/platform change that cannot honor the persisted New allocation
refuses before creation rather than allocating a differently prefixed worktree.
Every admission-file read validates its stored identity and field types;
corrupt state returns a structured error without disconnecting the writer.
Replay also checks the stored fingerprint and prompt kind against the request,
and Resume must retain its requested worktree identity, including after the
locked receipt reload.
A target without the request capability rejects before mutation.
## Local retained-prompt preservation (`retained-seed-v1`)

An ordinary local promptless resume can request preserved-handoff plans through
the call-scoped `AGENT_WORKTREES_RETAINED_SEED_PLANS=1` hint on its existing
resolve invocation. A supporting Engine may return `seed_preserved_id` with
`seed_preservation_version: 1` and `seed_pending: false`. Manager validates that
declaration and carries the identity through local shell
delegation using the strict `--preserve-seed-id` selector, not `--seed-id` or
staging, passing `AGENT_WORKTREES_DEFER_RETAINED_WARNING=1` on the relocated
local pre-resolve so the retained-prompt warning appears once in the interactive
resume summary. Re-resolution refuses missing or replaced intent; final admission-only
preparation revalidates the same identity without claiming it. Legacy terminal
prompt delivery is skipped for this plan.

An older Engine may ignore the optional hint and retain its original refusal;
an older Manager never requests the feature. An unsupported explicit selector
must reject before effects, without a weaker retry. No additional discovery RPC,
resident cache or delivery receipt is introduced. Recognized launch-seed module
fallbacks refresh their interpreter after runtime selection for admission-only
as well as prompt-delivery execution.

## Resident current-roster reads

### Live reporting context

The running resident advertises `worktrees-reporting-context-v1` through its
authenticated health response. Successful v1/v2 reads add `reporting_context`
outside `worktrees` and `projection`; feed `begin`/`update` and `heartbeat`
frames carry the same optional envelope. Its version-1 resolved shape is
`{version: 1, status: "resolved", hostname, machine, environment, execution_machine}`.
The three names are nonempty strings bounded to 256 UTF-8 bytes;
`environment` is `windows`, `wsl` or `linux`. Invalid/unreadable current
configuration returns `{version: 1, status: "unavailable"}`, never a retained
name. Reporting facts grant no ownership, allocation or transport authority.

The serving host uses the shared current execution resolver on every response
and heartbeat, reading current machine configuration without loading tracking
records, constructing a full project Config or spawning Git/CLI processes.
Names are not persisted in this envelope, and changing them neither advances
row/observation revisions nor changes a publication's freshness or quality.
Saved local responses retain their advisory rows and add the reading host's
current context. Remote consumers preserve the reporting host's envelope;
they must not derive remote names from the coordinator's local hostname.

Resident publication removes `machine`, `platform`, `machine_identity_version`,
`environment` and `execution_machine` from stored worktree rows and their nested
`caller_state`/candidate naming projections. Original `caller_worktree` and
claim/allocation locators remain unchanged. The next normal complete publication
replaces older row/index naming snapshots; there is no bulk migration or
historical-event rewrite.

Platform-filtered reads select the reporting process's OS substrate before
resolving row IDs or codenames. Matching filters use the platform-free index;
other platforms select no rows without resolving ambiguous aliases or decoding
excluded rows. Producer point-refresh selection and completion use that same
rule. All v1/v2 wire rows retain a transient `platform` for independently updated
receivers, including unfiltered reads. It is not stored per worktree or derived
from the machine registry. Its byte cost is checked before publication; naming
renames or unavailable registry mappings cannot change semantic rows or their
revisions. Saved responses reapply this compatibility field without writing
the database.

Naming-free publications use durable storage format 2, while both live protocols
retain wire `projection.schema_version: 1`. An older saved-roster reader's
strict format-1 gate refuses the platform-free index instead of misreading it as
an empty platform selection. Its ordinary authenticated v1/v2 resident reads
still work; saved fallback during resident absence requires an updated reader.
New readers accept formats 1 and 2, and an older elected writer's next complete
publication restores format 1 without a migration.

Older saved publications retain their original semantic body for rollback.
If that body cannot satisfy a requested platform filter, admission refuses it
rather than treating a stamped platform as current identity. Older receivers
ignore the additive reporting envelope; a provider rollback may omit it.
Missing context means live reporter naming is unsupported, not that the reader
should invent it. The reporting-context capability alone does not certify
durable row/index naming removal on an older provider.

Manager's production readers admit the envelope separately as receiver-only
`_reporting_context`, stripping it before semantic-row validation or comparison.
When present it supersedes row naming tuples; `unavailable` withdraws those
names rather than reviving a stored tuple. An absent envelope retains the legacy
baseline. A changed heartbeat context repaints admitted naming without changing
row revisions, observation times, freshness or source/transport selection.
Availability-only frames and legacy heartbeats without the optional property
retain the last admitted context until a new complete publication replaces it.
Malformed context or a wire row injecting receiver-only reporting metadata is
rejected before replacing committed rows. These facts cannot retarget actions:
configured source identity and transport authority remain separate.

### Current publication and selection

The separate [`record --worktree-id <exact-id> --json`](cli-reference.md#exact-durable-record-read)
API reads one ground-owned durable record in the receiving project's tracking
namespace. It is metadata, not a roster fallback, resident computation,
live-state probe, or launch/takeover permission. Consumers needing an exact
allocation identity may use it before roster publication; ordinary listing
readers still must not scan tracking YAML or independently compute facts.

The Manager requires `list --json --current`. Ordinary JSON/stream listings
also select that authority while resident monitoring is enabled; explicit
profile-history inspection and glance retain their separate workflow paths.
`--classify`, `--cache-only`, `--fresh` and exact IDs/codenames do not
authorize a different caller-side computation. An ordinary point read selects
one indexed slot without backfilling sessions or enumerating the fleet.

Explicit `--worktree-id <id> --refresh` requires the running resident's
`worktrees-refresh-v1` capability, discovered through the existing authenticated
health response. It sends a fresh 32-character hexadecimal `refresh_id` on the
current-roster point request. Only the producer reconciles the selected record's
session registry and bound/mux liveness. The request remains `unready` until
that reconciliation is included in a successful publication. An unrelated
publication, missing mux observation or failed publication cannot acknowledge
it. Freshly observed mux absence is not overridden by a cached managed-mux
receipt for that selected record. The resident keeps that older observation
superseded across later publications for its remaining cache-freshness window;
a higher mapping revision or a later received observation may supersede it.
This bounded protection survives request retirement within the resident.
Native process queries use the existing tri-state liveness reader, including
conclusive exit of a retained Windows process handle. Access-denied/image-query
failures, unreadable session directories and unreadable/malformed Bridge locks
cannot establish absence.
For an unindexed legacy record, the sanctioned backfill sweep must establish
complete, attributable workspace discovery; unreadable, missing or malformed
candidate metadata cannot become an empty authoritative registry. The normal
backfill API retains its best-effort default for existing callers.

Strict reconciliation probes outside the record lock, then takes the canonical
required-sidecar lock and rechecks the record incarnation and observation fence.
It saves registry and liveness together through the canonical writer and rereads
the actual mapping before publishing the confirmed record. Contention, failed or
unconfirmed writes, and concurrent fenced changes cannot earn a completion
receipt. Best-effort background stamps do not satisfy this operation.

Success adds `point_refresh: {request_id, generation, revision}`, identifying
that request's publication barrier. The reader verifies the request ID, current
generation and a positive revision no later than its returned roster revision.
Repeated reads of the same request reuse its completion; changing its project
or selector refuses. An ambiguous selector rejects only its request, without
poisoning the project's ordinary publication. The resident retains at most
128 requests, evicting only completed or rejected entries, and clears them
on admission closure/re-election. Refresh
is a point operation, incompatible with passive/bootstrap/feed requests.
Older callers retain their existing read behavior; a newer explicit-refresh
caller refuses a resident missing this optional capability before requesting
reconciliation. Ordinary reads remain available after provider rollback.
No caller-side reconstruction, advisory fallback or automatic runtime update
substitutes for the requested observation.
Unavailable observations terminate only that request with `refresh-unavailable`;
the retained request ID does not repeat the failed work. Ordinary Git/tracking
publications and feed updates continue without acknowledging the failed refresh.
Unconfirmed owned-process cleanup remains a hard producer failure.

The existing authenticated monitor control endpoint advertises
`worktrees-current-v1`. Its request carries `contract_version: 1`, project,
optional status/platform/ID/codename selection and Boolean `include_missing`.
The CLI maps `--all` to `include_missing: true`, retaining complete inventory,
including archives. Its default `false` selects present, non-archived rows:
a retained checkout cannot make an archive active again. Publisher-built
selection indexes apply that predicate before suffix resolution and feed
barriers. Archived rows remain in complete publications and exact explicit
inventory reads; an archive transition removes only their default membership.
Clients reject an older resident or saved selection that still admits an
archived default row, without recomputing facts or rewriting the saved store.
An optional Boolean `passive: true` marks a demand-free read: the resident
answers from its publication but neither renews project scan demand nor wakes
its producer for an unpublished project, and the feed refuses it. Its
`projection` adds `freshness: {"refreshed_age_s", "bound_s"}`: the monotonic
age, measured when the read is served, of the fact collection behind this
resident's last successful publication of the project (`null` before its first
publish since election) and the bound `max(45s, 3 × monitor interval)`. A missing or overdue refresh
adds `availability.status: stale` unless a publication-failure label is
already present. Consumers treat a passive roster as current only with a
proven in-bound freshness; a reply without it (older resident) remains
non-authoritative. Residents
that predate the field reject it as `invalid-request`; a passive client then
returns the labeled advisory saved roster, never a demand read.
Worktree state-change notifications (`worktreeChanged`) queue the changed
path and wake the resident; the next sweep republishes the resolved project
(or every published project when unresolved) without recording demand. The
project stays queued until a publication succeeds, for at most three sweeps,
so a sweep that fails or defers before publishing does not drop the event. Mux
lifecycle feeds the same queue: a managed-mux observation whose committed
facts change (for example `live` or attached clients) notifies its worktree
path, and a sweep that prunes a registered direct-lane session missing from the
mux listing notifies that session's path. A newly listed direct-lane session is
served and published by the sweep that discovers it.
Results carry `ok`, `contract_version`, `worktrees` and `projection`:
schema version, generation, revision, observation timestamp, complete-roster
and selected-row counts, and quality. Current rows are independently bounded to 64 KiB and omit
growing resources, PR/session/profile histories and graphs. Exact claim totals
and kinds remain in `claims_assets`; full claims use explicit on-demand details.
The bounded current identity fields include string `creation_nonce` and Boolean
`head_yielded`, preserving creation identity and resumable yielded-head semantics
without carrying the creation or session-transition histories.

The resident publishes complete project transactions into its SQLite WAL
store, changing only semantic rows whose values changed, then swaps the
in-memory publication. It claims the writer generation
only after monitor election. Drained/superseded endpoints refuse current reads;
a late predecessor cannot reclaim the durable owner. Failure retains the
last complete publication with explicit `availability.status: stale`.
Missing publication, malformed data and incompatible capability are explicit
errors, never fabricated empty rosters. Confirmed successful empty publication
is distinct and deletes the prior rows.

If rollback elects a previously superseded resident again, it replaces its
fenced publisher with a new generation before republishing. The obsolete writer
remains permanently closed; current election authority is checked again during
the durable ownership transaction. An elected resident retries failed
publication activation at its existing monitor iteration boundary, not in a
reader. Cutover health rejects unavailable roster subsystems even when an older
resident reports broad readiness. A passive, unpublished candidate may report
an unready roster before promotion, but a published candidate must serve the
roster capability. Rollback eligibility is separate: a reachable, nonterminal
predecessor may be restored and undrained even while its old publisher is
fenced. Shutdown closes admission under the same lifecycle lock as recovery
and cannot be undone by promotion or undrain. A retiring feed's notices retain
its last committed generation and cursor, even after the resident creates a
replacement publisher.

Unreachable, slow, upgrading or incompatible residents permit only an
independently indexed durable read, labeled `quality: advisory` with an
availability reason, or an explicit unavailable error. Ordinary readers never
load tracking YAML or compute git/session/mux facts in any such branch.
Readers use the existing owner token without creating or replacing it.
The Manager displays advisory/stale labels and never overlays Group C
reconcile onto a current row. Unsupported `--current` is an actionable upgrade
error; optional-flag retries cannot remove it.

After admitting missing-resident startup, a one-shot read returns the saved
database publication immediately when available instead of waiting behind live
refresh. It remains advisory with its original observation time and generation.
Startup without a usable saved publication retains the bounded API wait and
explicit retryable unready result.

The one-shot `--stream` current snapshot emits `begin` with the publication
and selected row count, `worktree` frames from that same publication, then
`done`. The Manager admits a complete barrier before replacing its rows and
rejects mixed revisions, duplicates and incomplete snapshots. This one-shot
contract remains one-shot for existing consumers.

### Message activity and native mutation wakes

Current rows may add `message_activity: {"version": 1, "last_message_at":
"<ISO timestamp>"}`. A null timestamp means the producer supports the fact but
has no usable message evidence. This is the latest root user or assistant
message across the worktree's registered, non-detached sessions, compared by
instant across timezone offsets. Resume, completion, intent, usage, heartbeat
and filesystem timestamps are not messages. Session discovery remains
registry-driven. The existing incremental turns sidecar caches only counts,
file identity and message timestamps, not conversation bodies; legacy caches
rebuild once when first read by the new counter.
Historical timezone-less message timestamps are interpreted by their producer
and normalized to an offset-bearing UTC instant before caching or publication.

The passive extension also writes `messageActivityVersion: 1` and
`lastMessageAt` to its own `substatus.json`, including sessions without an
intent. This closes the event-before-log-flush window. Only real root message
events advance the timestamp. Intent/rest writes retain the last message
instant. Normal pulse coalescing remains bounded to 2.5 seconds.

Manager uses a supported message timestamp for both USED and recency sorting.
Missing, invalid or unknown-version optional facts retain the legacy resume,
then completion/start fallback; future-clock ages clamp to zero. Display and
sort ages compare UTC instants, so a daylight-saving repeated hour
cannot reverse recency. Legacy timezone-less fallback values retain local
interpretation.
Existing bounded additive JSON readers ignore the new property. New readers work with
old producers and provider rollback without new CLI syntax. An old producer's
strict saved-row validator may reject an expanded advisory snapshot until that
producer makes its own current publication; it must report unavailable rather
than reinterpret the new fact. No legacy field changes meaning or is retired.

The existing hook rendezvous advertises `worktree-change-v1` only while its
serving generation has a change callback. Qualified callers send one
`worktreeChanged` frame with version 1, existing token, `hook_generation`,
one-second deadline and `payload: {"cwd": "<absolute path>"}`. The path is at
most 4,096 UTF-8 bytes; null requests a coalesced wake of already-owned rosters.
There is no reply, policy invocation, service bootstrap or new publication
authority. Stale generations, malformed frames and closed/unadmitted owners
decline the frame. A successful send means bytes written, not accepted work
or a publication receipt.
Admission, the wake callback and idle-demand renewal share the final-idle
decision lock, with a 50 ms acquisition bound and deadline recheck after entry.

Record commits defer bounded metadata-only wakes until all record/pair holds
have released, without enabling optional record/receipt evidence capture.
The session extension uses its injected selected-installation catalog and
the actual owner's advertised capability, never a package version, PATH
lookup or per-message subprocess. Before connecting, the lock's namespaced
receipt/marketplace/root tuple must match the selected binding; legacy mode
refuses namespaced receipt or marketplace markers. Missing/legacy support skips only the
optional wake; existing lifecycle and periodic correctness paths remain.
Managed mux mapping changes and restored freshness wake the same owner;
timestamp-only heartbeats do not. That owner uses its own fresh,
project-qualified managed mappings when publishing mux state.
Manager compares incoming rows before remapping the keyed visible view;
unchanged live ticks do not repeat grouping/sorting for focus restoration.
Changed rows request a full native repaint on the next UI tick instead of
waiting for the slower cosmetic pulse. Incomplete source prefixes retain the
existing last-good-row merge rules.

Reclaim requests one post-effect wake even when cached liveness hints did not
change, then retains its existing authoritative clearance wait. Process exit,
state cleanup and roster confirmation remain distinct. A delayed publication
does not authorize repeating termination, clearing a new owner or reconnecting
every consumer.

### Explicit-project held-feed entry

Canonical `--project NAME list ... --follow` invocations share an early entry
between `python -m agent_worktrees` and the package's console declaration.
The syntactic selector performs no configuration, filesystem or process work.
Duplicates, abbreviations, implicit routing, help, unknown options and missing
values decline to the existing dispatcher exactly once. Both paths use the
same list argument declaration; accepted feeds retain canonical project/CWD,
registry and installation-cell resolution, demand registration, authentication
and shutdown behavior.

The healthy current-roster client supplies its canonical runtime root to the
existing control path helpers rather than loading monitor recovery machinery
to discover that root. Recovery remains lazy and retains its existing
unavailable/advisory behavior. Library import of `agent_worktrees.__main__`
never runs the early selector. This is import/dispatch separation, not a new
read authority, a new receipt operation, or a latency guarantee.

### Negotiated observation contract (v2)

The owner additionally advertises `worktrees-observations-v2`. A consumer
that has discovered that capability may request `contract_version: 2` with
the **same bounded selection fields** on `worktrees-read` or `worktrees-feed`.
`worktrees_observation_contract.negotiate(request, capabilities)` selects v2
only from already-observed capability evidence; it performs no discovery,
ownership probe or read. Old strict request parsers must receive v1. Existing
CLI flags and Manager loaders still select v1; the v2 parsers are available
for separately staged consumer integration, not an implicit wire upgrade.

V2 retains the existing projection fields and **schema_version: 1**. The wire
contract version, durable schema version and opaque elected-writer generation
are distinct. Every row adds `semantic_revision` (last semantic change in the
current generation). Its `fact_provenance` retains quality, with observation
times moved into a separate `observations` list:

The 65,536-byte row limit counts the complete compact UTF-8 v2 row, including
the actual decimal width of `semantic_revision`. Legacy field/type validation
still applies separately to its semantic fields. The publisher checks every
projected row before committing the atomic wave; one oversized row rejects the
whole wave without advancing its head. Engine and Manager admission enforce
the same complete-row limit. Manager's four locally derived metadata fields
are excluded only when revalidating already-admitted rows, never at raw
ingress. V1 row capacity and the schema-1 storage limit remain unchanged;
a compatible older writer's row that cannot fit v2 is refused explicitly on
that v2 read, not truncated or rewritten.

V1 reconstruction starts from semantic fields and overlays only the current
observation entry. Removing an optional closure observation therefore removes
its `computed_at` from live and advisory v1 output, even when the unchanged
semantic payload is retained without a row write.

Publication snapshots each input row from its validated encoding before
advancing the input iterable. Reusing or clearing an iterator-owned dictionary,
including its nested fact values, cannot alter earlier row identities or
observations in the atomic wave.

Current in-process reads reuse that producer validation, including the complete
v1/v2 wire-byte checks, rather than re-encoding each selected row. They still
decode fresh result objects and reconstruct current observation timestamps when
an unchanged semantic slot is reused. Durable advisory reads retain full schema,
type, nesting, identity and wire-byte validation; a response quality label does
not grant the current-read fast path.

```json
{
  "id": "tree",
  "facts": {
    "session": {
      "quality": "current",
      "observed_at": 1000.0,
      "observation_revision": 11
    }
  },
  "derivations": {
    "closure": {
      "computed_at": "2026-10-22T12:00:00",
      "observation_revision": 11
    }
  }
}
```

There is exactly one observation entry per selected row, including an empty
`facts` object for rows without fact provenance. The fact groups are `record`,
`git`, `mux` and `session`. An unavailable fact has a null `observed_at`;
timestamps and revisions are validated, not truthiness-coerced. Optional
`derivations.closure` carries the closure descriptor's computation time,
which is also observation metadata; its domain facts remain in the semantic
row. No arbitrary `*_at` fields are removed: activity/lifecycle timestamps
remain semantic. Unchanged fact observations retain their observation revision.

Current rows also admit the serializer's Boolean
`mux_observation_unavailable` and `session_lock_observation_unavailable` markers.
Unavailable terminal or session-lock observations must not prevent publication
of the entire roster. These markers preserve unknown ownership; they do not
turn a missing observation into evidence that a session has stopped.

The v2 feed adds one bounded `observation` frame per changed observation entry,
with the same `projection` and `observation` object above. Initial observations
follow their semantic rows; updates retain the full order frames. Receivers
stage both kinds until done/commit. Duplicate, unknown, mismatched-quality,
future or regressing observations are rejected. A heartbeat changes neither
facts nor observation time; publication revision may advance without a
semantic row delta. Manager parsers expose admitted metadata as `_observations`
and `_observation_derivations` alongside `_projection`; source-store/UI
integration is separate. A publication cursor is not a point-row floor.

Durability remains backward-compatible: additive observation tables are bound
to a project generation/revision; the original schema-1 row/head/index tables
and election mechanism remain usable by older supported writers. The semantic
row keeps its last changed v1-shaped payload. Current v1 reads reconstruct
latest actual observation timestamps from the matching side data; an older
reader can still read the valid, conservatively older timestamps. If an older
elected writer publishes, its generation/revision no longer matches the side
data: its complete v1 payload wins and no stale metadata is overlaid.
No new source-version election rule or per-read owner attestation is added.

Rows, observations, deletion, head and order/index changes commit in one
transaction before live visibility or notification. Failed writes preserve
the prior complete publication. V1 retains truthful whole-row deltas, including
observation changes; zero semantic-row deltas are the negotiated v2 guarantee.
Neither protocol implements targeted observation requests or mutation receipts
yet; those remain separate owner operations.

### Test-only contended-host tier

The native Worktrees and synthetic Manager deadline fixtures accept
`WORKTREES_TEST_BUDGET_FACTOR=1|2|3`, default `1`. This is an explicit
per-run test opt-in, not a runtime setting or a new production deadline.
Selected fixture waits, deliberate delays and teardown budgets scale together;
semantic, source/cursor, restart-count and cleanup assertions remain intact.
The original nominal two-second goal is still measured separately.

Reports distinguish `contended_test_pass`, factor, actual elapsed time and
`nominal_qualified`. Factors above one never set nominal qualification true.
A contended-tier pass does not erase a failed nominal run, authorize merge,
or change production settings. The source effort's validation record carries
the bounded selectors, actual results and remaining performance work.

### Held current-roster feed and cutover

`list --current --stream --follow` is an additive held contract. `--follow`
implies current/stream authority even without the other flags. The same
authenticated control endpoint advertises `worktrees-feed-v1`; the CLI
negotiates that capability, relays complete transactions over stdout and
uses the existing owner token. It never silently removes `--follow` or
`--current` on capability skew. The Manager's local and machine-SSH loaders
use this path by default; `AGENT_WORKTREES_PICKER_STREAM=0` explicitly selects
the current one-shot compatibility path instead.

One-shot reads and held-feed admission check a retained route's recorded
process identity before dialing it. A confirmed exited owner or PID/birth
mismatch enters the existing missing-owner recovery path; this avoids a short
Windows connect timeout hiding a dead endpoint as a slow live peer. Legacy
routes without a PID and owners whose birth cannot be read retain the existing
transport behavior. Ensure, restart and candidate incumbent admission use the
same exit-aware liveness predicate, so a retained exited Windows process object
cannot veto that recovery. Unsupported native-exit platforms retain the existing
PID/birth check. A live-peer timeout never authorizes replacement.
The `machine-ssh:` source-ID namespace is stable for both local and remote
machine sources; it is not transport evidence. Local Manager failure notices
explicitly identify local execution (no SSH) and the resident current-roster read.

#### Saved bootstrap during cold startup

The additive `worktrees-feed-bootstrap-v1` capability admits Boolean
`bootstrap: true` on a held feed request. Without that explicit request, the
existing v1 feed is unchanged. Manager's direct transport sends it only after
the authenticated resident advertises support. The CLI's existing
`--follow --cache-only` combination opts into saved bootstrap output and
negotiates the resident extension; older engines already accept `--cache-only`
and retain their ordinary feed behavior.

An opted-in CLI may flush its bounded saved DB transaction before connecting or
launching the resident. An admitted resident with no first current publication
may likewise serve its saved transaction. These use ordinary
`begin`/`worktree`/`done` barriers, but retain `quality: advisory`, original
generation/revision/time, and explicit advisory availability. They never claim
current authority, rewrite the database, or run Git/tracking/session discovery.
`pending` frames before the first current publication keep the idle connection
alive without extending an unfinished transaction. A real producer failure is
an error, not an indefinite startup wait.

The first complete current `begin`/`done` transaction atomically replaces saved
rows, even when its generation differs. Current rows cannot reset to advisory
rows; late cached loader results cannot overwrite an accepted current source.
Manager displays saved rows while loading and does not include that source in
its authoritative-roster set. A structured retryable `unready` keeps loading,
not the generic failed-load screen. Missing direct local transport falls back
only to the existing CLI recovery owner; live-peer or authentication failures
never authorize a replacement daemon.

Before a current publication, cutover notices carry the resident generation and
null cursor, even when advisory rows have already been displayed by the CLI or
resident. Receivers retain those rows and reconnect; saved revision numbers are
never incremental-update bases. Every new full snapshot resets its observation
set, including v2 rows removed or revised in the new generation.

The path-gated/manual `Cold roster native acceptance` workflow runs the focused
client/feed/runtime/recovery and Manager consumer packets on disposable Windows
and Linux workers. It preserves ordinary test deadlines and is separate from
required unit-only CI. Its fixtures own temporary databases, sockets and child
processes; it does not exercise a shared mux or qualify a full host installation.

An admitted feed registers its project notification before reading its initial
publication. Its `begin` includes the complete projection, `selected_count`,
`cursor` (the project publication revision) and null `base_cursor`; `done`
commits all initial `worktree` rows. A later `update` names the same generation,
a strictly greater cursor and the prior committed `base_cursor`. Changed rows
use `worktree`, removals use `delete`, and `commit` atomically admits the result.
Each update also includes the complete committed identity order in `order`
frames of at most 128 IDs. Receivers require an exact permutation of the final
selected roster and rebuild in that order at commit, including reorder-only
publications and front insertions without re-emitting unchanged row values.
Selection changes caused by current facts are inserts/removals in that same
transaction. A publication racing initial delivery remains signaled until the
reader has incorporated it; readers never splice partial rows into a visible
roster.

At most 32 feeds are admitted per resident. Each subscription holds one
notification stamp, not a queue of row payloads. Slow readers diff their last
committed roster against the latest complete publication, coalescing any number
of intervening revisions without losing the final selected state. CLI/Manager
transaction buffers remain bounded by the two current rosters and each row's
schema, not historical update volume. Individual frames have a byte/character
bound. Initial and update transactions have total deadlines; heartbeat progress
cannot extend an unfinished publication. Idle heartbeats do not re-read or
decode an unchanged roster. Producer failure emits an explicit availability
change while preserving the last complete rows.

Relay error frames carry `error.code`, `error.message` and Boolean
`error.retry`. Disconnect and unready responses permit reconnect; live-peer
timeouts, malformed transactions, incompatible capabilities and authentication
failures are terminal for that load. The Manager retains labeled last-good
rows but stops automatic CLI respawn for terminal errors until an explicit
reload. The Manager separates its existing bounded source process/SSH startup
budget (20 seconds by default) from two-second snapshot/update publication
and five-second idle heartbeat deadlines. Only an admitted `begin` or `update`
starts the transaction deadline; intermediate frames cannot extend it.
Its own transient transport watchdog expiry permits cancellable reconnect
with bounded backoff and visible failed/stale state. Explicit terminal peer
errors remain terminal. Neither classification authorizes daemon restart,
polling fallback or caller-side fact computation.

Held projects remain demanded for the subscription lifetime; cancellation
releases the subscription and resumes the ordinary bounded linger. Planned
drain, update, shutdown or supersession sends `going-away` with reason,
generation and last cursor before the feed closes. Both feed subscriptions
and ordinary current-read handlers participate in monitor drain accounting,
including ordinary response delivery. The existing status-monitor installer
and activation/cutover path still own the daemon; no service, competing updater
or cutover deadline increase is added.
Successor promotion refuses adoption when current-roster authority activation
fails. The unpublished successor retains retry state; it cannot sweep or
acknowledge adoption until activation succeeds.

Each committed publication advances the Manager's relative age, last-used and
pulse presentation, including unchanged rows, without recomputing domain facts.
The Manager retains explicitly stale last-good rows during reconnect, then
replaces them only after a complete new-generation snapshot. Each retry starts
the selected CLI again, re-resolving daemon discovery. A retained route whose
listener refuses/resets a connection gets the existing bounded recovery;
a slow, malformed or incompatible live resident does not get rebooted or
license independent recomputation. Graceful notices and abrupt disconnects are
reported distinctly. Provider-exec sources retain their separately negotiated
one-shot contract. Full claims remain an explicit background details request,
not a feed payload.

## Provider-backed source registry

Venue providers may add project-scoped Picker sources by writing JSON registry
documents under `~/.agent-worktrees/sources/` (or
`AGENT_WORKTREES_SOURCES_DIR`). Each file owns one provider namespace and uses:

```json
{
  "schema_version": 1,
  "provider": "example-provider",
  "sources": [
    {
      "kind": "provider-exec",
      "project": "example-project",
      "target_id": "target:stable-id",
      "instance_id": "replaceable-instance-id",
      "label": "Restricted target",
      "alias": "restricted-target",
      "shell": "bash",
      "resolve": ["/absolute/provider-command", "resolve", "target"],
      "connect": ["/absolute/provider-command", "connect", "target"],
      "venue": {
        "provider": "example-provider",
        "target_id": "target:stable-id",
        "instance_id": "replaceable-instance-id",
        "transport": "provider-exec",
        "ready": true,
        "posture_verified": true,
        "assignment": {
          "kind": "lease",
          "effort": "example-effort",
          "acquired_at": 1700000000.0
        }
      },
      "capabilities": {
        "list": true,
        "messages": true,
        "sessions": true,
        "refresh": true,
        "create": false,
        "resume": false,
        "cleanup": false
      }
    }
  ]
}
```

The provider and stable target ID form the canonical source ID. The replaceable
instance ID does not: when live resolution reports a different instance, the
Picker invalidates rows derived from the prior instance before fetching again.
The assignment identifies the provider-owned lease captured at registration.
Live resolution must return the same assignment; a released or reassigned target
fails closed even if its stable target name is reused.
Descriptors are filtered to the active project, validated independently of
provider packages, and rejected unless their provider/target/instance identity,
assignment, transport, readiness/trust fields, capabilities, exact SSH alias,
and absolute resolve and connection commands are structurally valid. On POSIX,
the registry directory and descriptor files must be owned by the current user
and must not be group/world-writable. Display labels are bounded and may not
contain control characters. Schema version 1 permits only `list`, `messages`,
`sessions`, and `refresh` to be enabled. Mutation dispatch also rejects
provider sources independently of the capability map. One malformed source
entry does not suppress valid siblings in the same provider document, while
every descriptor sharing an ambiguous canonical source ID is rejected.

Each Picker setup or refresh captures the machine roster and provider registry
once. Tabs and the live loader consume that same snapshot, so a concurrent
registration cannot create a tab without a matching loader source (or vice
versa).

Provider rows retain blank legacy `machine` and `env` fields; they are scoped by
`source_id` and display `source_label` rather than inventing a physical-machine
identity. A source whose descriptor is not ready and posture-verified remains a
disabled tab and is not contacted. Operations fail closed against the source
capability map. The first
provider-exec contract permits only listing, recent-message/session reads, and
source refresh; unsupported create, launch, lifecycle, maintenance, profile,
and contributed worktree actions are not rendered and cannot fall through to a
local execution path. Row selection uses canonical source identity plus the full
worktree ID for provider rows; the four-character suffix remains display-only.
Message and session reads re-resolve the venue immediately and require the
row's recorded instance and assignment before SSH dispatch. Provider reads use
the descriptor's absolute connection command directly as an explicit
`ProxyCommand`; the provider rechecks the stable target, instance, and lease
assignment while admitting that exact connection. Active provider reads block
lease release and expired-lease reassignment, so validation and transport cannot
straddle a reassignment. The row also records a fingerprint of the provider's
alias, shell, resolve argv, and connection argv; immediate reads reject a
registry rewrite that changes any transport field after the row was displayed.
Provider worktree IDs are quoted as one remote-shell argument before execution.
The provider command uses an owner-private stable launcher that resolves the
currently active runtime and starts it in Python isolated mode, so registrations
survive runtime-slot updates without admitting project-local module shadowing.

Because the Manager self-updates **out of band** from the plugin (it wraps
Copilot launches; the plugin can't self-install mid-session), the two can be at
different versions on the same machine. So the `--json` verbs the Picker consumes
are a **stable, versioned contract**: the engine keeps them backward-compatible
within a contract window, and a newer Manager tolerates an older engine —
degrading a single feature rather than failing (the *version-skew-tolerant
contract* property). The current-roster authority capability is a deliberate
exception: older engines require an upgrade, because dropping that capability
would admit an independent computation rather than merely omit presentation.

This document **pins** that contract: the verbs, their required flags, and the
compatibility rules. Change a pinned verb's output shape only additively;
retiring or renaming one is a breaking change that must bump the contract
version and be coordinated with the Manager.

> **Contract version: `1`.** Bump on any breaking change (removed verb, removed
> or retyped field, changed flag semantics). Additive fields do **not** bump it.

## Git-disposition computation

Batch `list --json --classify` and per-worktree `worktree-status-bundle` share
`worktree_git_facts.compute`: checkout existence, git classification, finalized
tracking override, and session-turn CONVO refinement. The batch path does not
fetch and retains its observed live-session ACTIVE precedence. The bundle
requests a fetch with `active_paths=None`, keeping its independently reported
liveness fact from short-circuiting actual git inspection. Bundles use the
record's durable `session_turns`; batch lists use their targeted session scan.
Those observations and fetch modes may legitimately yield different answers.
Neither refinement discards the leaf's fetch-attempt/failure or sync fields.

Both coalescing request servers run inside the one resident status-monitor.
Their project-batch and single-worktree request shapes, rendezvous fields, and
cache policies remain distinct. Worktrees current-roster requests now read
owner publications rather than invoking those compute callbacks. Other bundle
consumers retain their separate contract; this does not assert consolidation
or a held incremental feed for every pivot.

Resident warming of recently requested list shapes shares read enrichment
within one pass when their tracking-status, platform and checkout-existence
selection is identical. The selected records, session scan, git classification,
mux observation and reclaim observations are computed lazily once for that
selection. Each requested shape still renders and publishes its own payload:
classification, mux details and assignment history are not leaked into shapes
that did not request them. Different selections remain separate.
Shared enrichment cannot be used for session-state stamping; resident warming
keeps that existing write path disabled.

These observations are discarded when the pass returns, including unavailable
reclaim observations. The next pass re-reads mutable state; ordinary standalone
reads, `--fresh`, output cache keys and existing freshness leases are unchanged.
This is per-pass work coalescing, not a new cross-pass cache or read authority.

## Invariants for every pinned verb

New and Resume prompts use one typed pending intent in
`<worktree-state-dir>/launch-seed.json`, staged through the resident daemon's
existing `tracking_write` authority. The same-code logged fallback follows
that authority's established no-request-sent/version-skew rules; ambiguous
sent writes are never silently retried.

Receiving-side mutation checks load the named project's execution-space
configuration without control-plane PR grafts. Machine-registry overlay
resolution likewise excludes PR discovery: neither authority path needs to
verify unrelated repositories' plugin activation. PR commands still load their
normal layered policy. This keeps prompt staging within the existing write
deadline without weakening project, machine, platform, or ownership fences.

Foreground New/Resume planning has no fixed aggregate deadline. The Manager
streams engine stderr while retaining stdout as the JSON plan and preserving
stderr error detail for version-skew handling. Configuration discovery,
repository synchronization, prompt staging and projection preparation report
start/end and elapsed-time heartbeats. Projection discovery/render waits for
completion at this boundary; sessionStart queues its separate bounded backup.
Individual Git, transport and mutation failure bounds remain in force, and
bounded automation may explicitly set a plan timeout. Slow preparation is not
a reason to abandon a successfully created checkout or skip projection work.

Preparation stages also append `launch_preparation` events to the owning
installation's rolling `logs/activity.jsonl`, without requiring a trace flag.
Each stage has a unique `step_id`, `phase`, `state` (`started`, `waiting`,
`finished`, or `failed`), monotonic `elapsed_ms`, process ID and, once selected,
worktree ID. Failures record only their exception type, never prompt text,
exception messages, environment values or command arguments. Seed transaction
execution records its own start/end in the receiving daemon, so a client
timeout can be distinguished from a transaction that later committed. Use
`activity --worktree-id <id>` or filter the JSONL by process and step ID; an
unmatched `started` event identifies the interrupted stage.

New and exact JSON Resume reuse the selected launch configuration when building
hook and owner environment values, rather than rediscovering plugin PR overlays
twice. The selected PR policy, including foreign-repo overlays, remains intact;
allocation-time locked policy revalidation is never cached or omitted.
Single-worktree liveness uses only that worktree's registered session IDs,
including bare sessions resumed from a different cwd, plus the mux probe.
An empty registry is cheap and does not trigger historical session discovery;
explicit recovery and the resident reconciliation cursor own registry repair.
Thus unrelated session history cannot multiply the cost of a resume check.

`session-role --hosting-evidence --worktree-id <exact-id> --json` is a separate
read-only corroboration mode for the Manager's private restart-evidence journal.
Its payload identifies `schema: "native-hosting-evidence"` and `version: 1`.
`confirmed: true` requires a current, unpaused active native head with real
conversation data, a live native process and a unique PID/birth-correlated mux
binding, followed by an unchanged owner-record reread. The result includes the
exact native UUID, native process birth identity, owner lifecycle revision,
worktree path, native platform, head revision and live mux/pane/incarnation
identity from the same binding observation. Dotted worktree ids are matched
using their canonical encoded mux name, not a lossy reverse-decoded id.
Positive Linux/WSL proof also matches the exact native session's open
`inuse.<pid>.hold` inode to that process and revalidates its birth identity.
`binding_proof: "inuse-hold-v1"` identifies this mandatory positive capability;
stale PID lock names, unavailable descriptors and unsupported native ownership
formats remain unconfirmed. Ordinary conservative liveness/death-detector
semantics are unchanged.
`recovery_binding_capability: "worktree-head-v1"` additionally binds the owner's
existing `worktree_incarnation` (creation nonce) and `head_revision`. The reader
never creates a missing nonce. Legacy or malformed nonce metadata leaves this
capability and incarnation null without changing ordinary hosting evidence.
The Manager preserves this historical binding for restart-candidate freezing;
it is not current task/hold admission or permission to launch.
Missing, uncertain, foreign, superseded or hosted-provider evidence
returns `confirmed: false` with a reason; unreadable owner state is a JSON error.
The mode requires an exact worktree id and never infers the daemon caller's
session, selects a filesystem-latest replacement, mutates a head, or launches.
Native Windows hosting proof remains explicitly unqualified. The payload's
`automatic_eligible` is always false: task policy, claims, holds, recovery
enrollment and launch admission remain their existing owners' responsibilities.

`embody --worktree-id <exact-id> --restart-request <json> --json` is an explicit
restart-only owner operation, separate from ordinary Resume and Bridge's
unseeded acquisition. Its 8 KiB object requires exactly `request_id` (canonical
UUID), `expected` (the restart-check object below), `source_epoch` (old
`platform`, `environment_id`, `boot_id`) and `native_incarnation` (`PID:birth`).
The old epoch must be different-boot/same-environment, and the old UUID/PID/birth
hash must match the recorded source activation. Current owner policy, dead
native process, absent mux and no staged typed/legacy seed are rechecked under
the existing lifecycle/native-admission guards and strict record lock before
invocation. Only an empty claim ledger or one canonical active producer-free,
nonopaque self-session claim for the exact original UUID and current
machine/project/worktree is admitted. The claim is retained unchanged. Mixed,
other or released claims, inbound ownership, dispatch provenance and profile
assignment remain unqualified; no task snapshot is promoted to an action-time
reservation. The same claim predicate governs explicit native acknowledgement.

The request ID is the Manager's existing frozen attempt UUID, not a replacement
conversation ID. Normalized native launch uses the exact original `--resume`
and full `--interactive` STATUS FIRST seed. Before mux invocation the owner
durably publishes `state: "launch-uncertain"`; only a successful mux return can
advance it to `mux-created`. Crashes, timeouts and failed outcome publication
never release the request for retry. An exact repeat returns the saved result;
a different request cannot overwrite an unacknowledged outcome. The receipts
contain identities and outcomes only, no transcript, seed text or executable
command. The private per-worktree store retains at most 16 receipts within
32 KiB aggregate, without eviction. No automatic caller or receipt-clearing
command is introduced.

Adding `--restart-receipt` is strictly read-only, even when no receipt exists.
It selects an exact retained request, including an older target boot in the
same platform/environment, without changing that frozen target or probing
current liveness. Launch and ACK still require their exact current boot.
The payload has exactly `schema: "native-restart-launch"`, integer `version: 1`,
the exact typed `request`, `state` (`not-reserved`, `launch-uncertain` or
`mux-created`) and false `seed_acknowledged`, `restored`, `automatic_eligible`.
The launch response additionally has `ok` and `repeated`; for these version-1
outcomes `ok` means only mux invocation succeeded, not that native restoration completed. `not-reserved`
cannot authorize launch. There is no unseeded, filesystem-latest, task-writer or
fresh-conversation fallback. Platform notification/startup and actual original
native identity/ready/seed acknowledgement remain separate qualification gates.

`embody --worktree-id <exact-id> --restart-ack <request-uuid>
--status-reconciled --json` is a mutually exclusive explicit acknowledgement
intent. The original resumed agent calls it only after the seed's status
reconciliation; neither Manager nor native registration emits it. No supplied
session environment variable, launch argv or caller-provided source witness
establishes this proof. Unsupported or unavailable native-source capture refuses
before configuration, fences or platform-specific receipt I/O. Under the
existing lifecycle/native-admission and strict record locks, it corroborates
the original UUID's live native hold, mux PID/birth, unique current activation
and exact target epoch against the captured invoking ancestry.
Current worktree incarnation/head revision must match the frozen request,
owner/activation revisions must advance, and the frozen original source must
remain unambiguous in retained history. Its inferred next-Start closure is
allowed; explicit/reasoned closure is not. Current pending handoff/seed,
pause/profile/dispatch policy and other/opaque/producer claims refuse. Only the
canonical active self-session claim introduced by normal native Start is allowed.

Successful publication advances either version-1 reserved state to integer
`version: 2`, `state: "seed-acknowledged"`, `seed_acknowledged: true`, and adds
exactly one `acknowledgement` object. Its exact fields are `native_session_id`,
`target_epoch`, `source_identity`, `native_incarnation`, `session_incarnation`,
`head_revision`, `owner_revision`, `activation_ordinal`, `status_reconciled`.
The status field is exactly true; the identities/revisions bind the actual new
execution to the frozen request. The bounded `session_incarnation` retains the
mux producer's token, including tmux's leading dollar sign (for example `$1:100`).
`restored` and `automatic_eligible` remain false.
`--restart-receipt` returns that version-2 object unchanged; the ACK response
adds `ok`, not launch/retry authority. An identical ACK revalidates current
execution/policy without rewriting storage. Missing/mismatched receipts,
changed executions and failed persistence refuse; no retry, clear or destructive
supersede operation is provided.

A new later-boot request can append only after the latest receipt is
acknowledged, with the same project/worktree/path/incarnation/head and original
native UUID. Its source epoch must equal that ACK's target epoch, and its source
PID/birth/identity and activation must match the ACK, with owner revision at
least the acknowledged revision. Existing current-owner fences still apply.
The entire history is validated on every read/write: request UUIDs and target
epochs are unique, no target revisits the initial source boot, and every
predecessor is acknowledged. Existing single-entry version-1/2 files remain
readable; multiple entries use an internal `native-restart-launch-history`
version-1 envelope without changing the individual public response schemas.
Reservation checks the 16-entry/32-KiB bounds, including maximum future ACK
growth and owner/activation counter capacity, before invocation. A failed
publication never authorizes clearing or retrying a launch. Historical ACKs
remain immutable while the latest request advances; ACK intent addresses only
that latest request. These contracts are not actual native CLI qualification.

`session-role --restart-check <expected-json> --json` checks a **single explicit
frozen identity** against the current worktree owner. The bounded (8 KiB)
object requires exactly `project`, `worktree_id`, `worktree_path`, `native_session_id`,
`worktree_incarnation`, `head_revision`, `owner_revision`, `activation_ordinal`,
`source_identity` and `target_epoch` (`platform`, `environment_id`, `boot_id`).
No ambient session, suffix lookup, nonce allocation or head mutation is used.
The response has `schema: "native-restart-worktree-check"`, `version: 1`, and
the exact typed `expected` object. `worktree_qualified: true` means the current
reduced worktree state, source-bound activation, transcript presence, proven
native death and absent mux matched, followed by an unchanged owner reread.
It is a provisional snapshot, **not** a reservation or a launch capability.
Changed heads/incarnations/lifecycle, terminal or paused worktrees, pause
history, pending handoffs/seeds, indirect/missing paths, ended or ambiguous
activations and uncertain/live processes refuse with a reason.
Mux listing errors/timeouts remain `mux-state-unknown`, not confirmed absence;
an empty successful listing is distinct from a failed probe.
The exact original self-session claim is also accepted by this provisional
check without a provider callback or new authority. Unknown/opaque,
producer-bearing, released, duplicate or foreign self claims refuse, as do
inbound ownership and a retained released-claim ledger.
Task provenance is not current task policy. A single active, producer-free task
claim with an exact `dispatch-local-task:` or `dispatch-central-task:` ref can
request `claim-status <id> --native-restart-policy` through its existing verified
claim provider, with a two-second callback budget and a required
no-self-provision guard. The registered writer prefix is preserved in both
legacy payload and same-cell peer invocation; a failed/old callback never
retries without the opt-in. There is no default-writer inference.
The versioned task snapshot must bind the exact task id, machine/worktree,
project lane and original native UUID to a started, positive-generation task
with no hold, steer, requested resume or active/preparing waiter.
Both `awaiting_steer` and the required Boolean `pending_steer` must be false;
an answered form with unread instructions is not an empty steering inbox.
Optional `task_policies` retains the matching ref and reduced owner snapshot.
Current generation is evidence for a future fence, not a generation reservation
or proof of continuity with an earlier task incarnation.
Opaque/unmatched dispatch provenance, legacy task refs, inbound ownership,
mixed/other/historical/producer claims and bound/profile-assigned worktrees
remain unqualified.
Unknown persisted state/ref/kind metadata is not canonical active-claim proof:
the owner codec retains `metadata_opaque: true` through projections and saves,
while preserving conservative active finality treatment. Malformed claim
collections/items retain opaque placeholders, not apparent absence.
Even a matching worktree always returns
`launch_authorized: false` and `automatic_eligible: false`.
Action-time task/claim admission, launch fencing and acknowledged restart-seed
pickup remain separate requirements. Ended shutdown activations are not reopened.
Malformed input or unreadable evidence is a JSON error. Native Linux/WSL
identity must match the requested target epoch; Windows, macOS and containers
remain unsupported rather than falling back to a different launch mode.

The Manager requests `resolve --stage-launch-seed --require-native-seed` for
prompted requests. The latter is a capability handshake: engines without the
native execution-leg fence reject it before allocation or staging. The fence
itself is unconditional in current engines, including direct stage callers.
Remote/cross-environment requests requiring this fence use the version-2
structured admission above, only for non-preview JSON New or cold Resume with
explicit prompt text. `--launch-attempt-id <hex>` optionally correlates that
request with the Manager's saved intent. The new `--require-launch-attempt`
fence also supports local and seedless resolution receipts; the legacy
ID-only option remains remote-native-only. Preview uses refuse. Both target hops
keep the native requirement. There is no weaker capability-stripping retry.
Launch-seed stage/take and structured admission exclude older resident handlers
through their declared verb versions and the existing same-code fallback.
Both retain launch-admission guards.

Staging validates the actual execution leg while holding the same strict
per-record lock that publishes the intent. Active, unknown, or opaque hosted
bindings refuse staging without replacing pending intent. Execution-leg
reservation and active/unknown publication acquire that same lock and refuse
while a typed or legacy launch prompt is pending. Thus a concurrent native seed
and hosted-provider activation have one winner, not two separately valid
preflights. Seed handoff also validates the leg in its record transaction.
Finishing the native handoff releases the pending-intent fence. An incompatible
activation never silently consumes or discards the seed; recovery history is
separate and does not reserve an execution leg.

`launch.seed_pending: true`, `launch.seed_id` and `launch.seed_kind` identify
the saved intent. The second resolve selects it with `--seed-id`, preserving
New/Resume provenance without restaging text or inferring configured argv.
Setup retains the seed until backend invocation; successful startup
acknowledges/discards it and supplies full `--interactive`. Setup refusal or
proven backend-start failure retains/releases it for the next cold attempt.
An ambiguous handoff keeps its intent and fencing identity, refusing automatic
resubmission. Older engines must refuse prompted requests before mutation;
ordinary seedless launches remain version-skew compatible.
Explicit replacement is a new intent identity. Reservations and acknowledgements
are fenced by that identity and a handoff token, so an old attempt cannot clear
or restore over a newer prompt.

Cooperative setup scripts declare the exact line
`# agent-worktrees:launch-seed-boundary-v1` and accept `-LaunchSeedRecord`,
`-LaunchSeedId` and `-LaunchSeedRuntimePython` (PowerShell), or the corresponding
`--launch-seed-record`, `--launch-seed-id` and `--launch-seed-runtime-python`
(Bash). They retain the saved intent through all setup
validation, then invoke the supplied runtime with
`-I -m agent_worktrees.launch_seed_exec --invoke --record <record> --seed-id <id> -- <backend> <args>`.
Only that backend invocation reserves ownership, and successful startup
discards it. The standard setup scripts implement this contract. Uninstrumented
legacy/configured setup commands fail closed for staged prompts, without execution
or record mutation; migrate to normalized setup or explicitly adopt this
boundary. Ordinary seedless commands are unaffected. A failure after backend
invocation may follow delivery and must not
automatically restore a potentially submitted prompt.

Journaled seeded setup additionally declares the exact line
`# agent-worktrees:launch-attempt-boundary-v1`, accepts `-LaunchAttemptId`,
`-LaunchResolutionId`, `-LaunchParentId` (PowerShell), or
`--launch-attempt-id`, `--launch-resolution-id`, `--launch-parent-id` (Bash),
and forwards these as the corresponding long options to the invocation helper
before its `--` delimiter. The standard scripts implement both contracts.
A v1 seed-only custom script is never given unsupported correlation flags or
silently allowed to drop a journaled attempt; it must adopt this additive
boundary or use normalized setup. Unjournaled v1 launches remain compatible.

- **`--json` → stdout is JSON only; stderr is logs only.** No TTY prompts, no
  color, no picker. `--json` implies `--no-mux`.
- **Non-zero exit on error, with a JSON error envelope on stdout.**
- **Project scope is explicit.** The Picker always names the project — either the
  `<project>` binstub or `agent-worktrees --project <name>` — never relying on an
  ambient cwd.
- **Provider invocation is attributable.** The agent-worktrees front door hands
  the Manager an exact immutable runtime argv. A directly-invoked Manager
  uses the deployment manifest as the provider identity attestation, then
  follows the provider's marker/fallback order to its immutable runtime. It never
  resolves the engine from an ambient same-named command on `PATH`.
- **Unknown flags degrade, not crash.** A verb must treat an unrecognized
  forward-compat flag it does not know as a no-op where practical, so a newer
  Manager passing a new flag to an older engine still gets a valid response
  (the Picker already falls back — e.g. dropping `--classify` — when an older
  engine rejects it).
- **Additive-only evolution.** New fields may appear; existing fields keep their
  name and type within a contract version.
- **Invoked off the render flow.** Because every read and action is a subprocess,
  the Picker calls these verbs from **background workers**, never on its Textual
  event-loop thread — reads via the `LiveLoader` threads, actions via
  `PickerScreen._run_bg`. A slow or hung verb must degrade a single row/action, not
  freeze the UI (see the render-flow invariant in
  [architecture.md](architecture.md#the-picker-render-flow----never-block-on-cross-processio-invariant)).

## Pinned read verbs (the Picker's data plane)

| Verb (as invoked) | Purpose | Notes |
|---|---|---|
| `<project> list --json --current --classify --mux-details` | The core enumeration from one resident publication, with git-derived `state`, sync tags, mux details and normalized reciprocal presentation. | `--current` is mandatory and cannot be dropped. Other optional presentation/selection flags retain compatibility retries. An older authority is an upgrade error or explicitly advisory durable read, never caller-side recomputation. |
| `<project> list --current --stream --follow` | Held current-roster snapshot, incremental upserts/deletes, atomic commit barriers and cutover notices, relayed by the CLI. | Requires `worktrees-feed-v1`; cursor/reset/lifecycle rules above apply. Unsupported authority is an upgrade error, never silent caller-side fallback. |
| `<project> list-sessions --worktree <id> --json` | Sessions belonging to a worktree. | |
| `<project> recent-messages --worktree <id> --limit N --json` | Last few conversation turns (the read-only Messages overlay). | |
| `<project> picker-paths --json` | Low-frequency Picker runtime paths: `{"version":1,"install_dir":"<abs>","installed_plugins_dir":"<abs>"}`. | Contract v1 additive addition for Phase 3d Group A. These are one-shot setup reads (pivot registry scan), not render-tick data. |
| `<project> picker-bootstrap --json` | Runner bootstrap decisions: `{"version":1,"project":"<resolved-project>","should_switch_cwd":<bool>,"cwd":"<normalized-abs-path>\|null","default_live":<bool>}`. | Contract v1 additive addition for Phase 3d Group B. This exposes the high-level decision `runner._prepare()` needs without pinning private helper names or config objects. `default_live` is the engine-owned "not inside SSH" decision; `cwd` is populated only when the caller should switch to the resolved anchor first. |
| `<project> picker-reconcile-local --json [--worktree-id <id> ...]` | Group C's coarse-grained local reconcile-and-stamp batch: `{"version":1,"rows":[{"id":"<wt>","pr":{...}\|null,"prs":[...],"pr_count":N,"session_bound_live":true?,"session_lock_live":true?,"session_lock_stale":true?,"stale_lock_pids":[...],"mux_session":<bool>,"mux_clients":N,"mux_attached":<bool>},...],"summary":{"platform":"windows\|wsl\|linux","requested_worktree_ids":["..."],"record_count":N,"pr_terminal_count":N,"bound_visible_change_count":N,"had_unresolved_bound":<bool>,"mux_scan_ok":<bool>}}`. | Contract v1 additive addition for Phase 3d Group C. Omitting `--worktree-id` means "all current-platform local tracking records"; repeating it narrows the sweep for a future per-row refresh path. The row keys intentionally reuse the Picker's existing list-row names for the Group C-owned subset only, so the Manager can merge this payload onto today's downstream consumers without inventing a second vocabulary. Best-effort lock semantics stay unchanged: record enumeration is lock-free, provider/network work never holds a batch-wide tracking lock, and any tracking writes still happen only through the engine's existing short-lived stamp helpers. |
| `<project> state-root --json` | Resolve the state-root checkout for visibility-gated pivots. | Existing state-root envelope (`state_root`/`source`/`repo`/`stateless`/`requires_external`/`bound`/`error`) is now also consumed by the Picker's contributed-pivot visibility gate. Callers may parse the JSON even when the command exits non-zero for an unbound external state root. |
| `<project> stage-update --indicator-state --json` | Cosmetic staged-update glyph state: `{"version":1,"indicator_state":"paused|checking|available|current|idle"}`. | Additive Phase 3d Group A extension on the existing `stage-update` verb. A newer Picker tolerates an older engine rejecting `--indicator-state` by degrading this glyph rather than failing startup. |
| `<project> get <key>` | Scalar project value (e.g. `machine`, paths). | Plain value on stdout, **not** JSON — a deliberate exception for single-scalar reads. |

`picker-bootstrap` also returns `workspace`, the tracked invocation worktree's
absolute root or `null`. The anchor and its ordinary subdirectories do not
enumerate worktrees; a linked
checkout first validates its Git worktree identity against one tracking record
and the invocation path. Unconfirmed identities retain the legacy tracked-path
fallback. Bootstrap does not adopt a checkout or rewrite tracking state.
Bare-launch headless detection skips unrelated control-plane PR topology while
preserving the normal layered headless setting.

The JSON bootstrap also carries optional
`project_config: {"config_dir":"<canonical-project-state-directory>"}`. It uses
the same project-state path authority as `get config-dir` without loading layered
configuration or machine topology. `repo_dir` and `machine` remain absent.
The registry anchor used for bootstrap is not an effective `repo-dir` substitute:
a machine-local repo anchor override can legitimately differ. Compatible
consumers retain their existing effective repo-dir and machine queries, while
older consumers may ignore the additive field.

The existing `picker-bootstrap --project-config --json` form loads and validates
the effective configuration once, then also returns `repo_dir`, the legacy
`machine` scalar, and optional `configured_machine`. The resident
`picker-bootstrap-v1` response carries the same fields. `configured_machine`
is either the explicit binding selected by the real project/global/drop-in
loader or JSON `null` for detected naming. It is not a new setting.
Its presence distinguishes known absence of a binding from an older response
that supplies no provenance; a plain `machine` scalar cannot establish that
distinction. Non-null values must be nonempty strings.

These additive fields keep bootstrap contract version 1. Older consumers ignore
them; newer Manager consumers retain the historical strict roster path when
`configured_machine` is absent, including after provider rollback. When present,
Manager combines that provenance with its own observed OS hostname/environment
and the actual optional machine map to derive its local source. This is naming
and routing context, not receiving-project or actual-record mutation authority.
Malformed/conflicting maps refuse, but missing local customization does not
require a new registry entry. No additional RPC, CLI flag or enrollment mode is
introduced, and existing effect-side admission remains required.

## Pinned action verbs (the Picker's control plane)

| Verb (as invoked) | Purpose |
|---|---|
| `<project> create [--json]` | Make a worktree, no launch (the programmatic "New worktree"). |
| `<project> resolve --json (--worktree-id <id> \| --new \| --base) [--bare-resume] [--machine <name> --environment <env> --target-no-mux]` | Emit the launch plan the front-end acts on: local resume/create/base-repo execution, or an environment-specific remote SSH handoff carrying the same selection. | Existing Group B remote seam; no payload/version change was needed for Step 2 because the remote plan already carries the Picker's public machine/environment answer (`action`/`ssh_alias`/`remote_command`/`machine`/`display_name`). |
| `<project> repair-stale-anchor --json` | Targeted stale-anchor self-heal: `{"version":1,"project":"<resolved-project>","status":"unchanged\|repaired\|still-missing","self_present_before":<bool>,"self_present_after":<bool>}`. | Contract v1 additive addition for Phase 3d Group B. One-shot background-safe repair hook replacing the in-process `_heal_stale_anchor_if_self_missing` dependency. |
| `<project> restart <id> --json` | Restart a worktree's session. |
| `<project> reclaim --worktree-id <id> …` | Kill the exact bound orphan process so a session can be re-opened. |
| `<project> reap-sessions --json [--worktree-id <id> ...] [--include-manager-owned] [--dry-run] [--grace-hours <hours>]` | Reap orphaned mux sessions in one background sweep. | Phase 3d Step 8 uses this for Manager-owned housekeeping: repeatable `--worktree-id` scopes the sweep to the Manager's own candidates, `--include-manager-owned` lifts the ordinary "hands off the Manager's mux lane" guard only for that caller, and the Manager may reuse the verb's existing dry-run / grace-window controls when validating or tuning that sweep. |
| `<project> reap-shells --json --yes` | Reap orphaned launcher shells in one background sweep. | Existing public verb, now consumed by the Manager's housekeeping thread instead of via an in-process import. |
| `<project> sweep-managed --json` | Reap leaked managed (`system`/`bridge`) worktrees in one background sweep. | Contract v1 additive addition for Phase 3d Step 8's focused housekeeping cutover. |
| `<project> sweep-finished-sessions --json` | Run the finished-session auto-clean sweep in one background pass. | Contract v1 additive addition for Phase 3d Step 8; preserves the engine-owned cleanup semantics while removing the Manager's last in-process import of the sweep helper. |
| `<project> finalize <id> --json` | Finalize a merged/completed worktree. |
| `<project> sync --worktree-id <id> --json` | Fast-forward a clean, strictly-behind worktree. |
| `<project> cleanup [--worktree-id <id>] [--clean] [--bare-only --yes] --json` | Remove completed/gone worktrees (single or bulk). |
## What is *not* in the contract

- **Human-formatted (non-`--json`) output.** Only the machine-readable shapes
  above are pinned; the pretty CLI rendering may change freely.
- **The bare, no-args invocation itself.** `<project>` with no args is the
  **seam** (DQ7): it resolves to the front-end (Manager if on PATH, else the
  bundled Picker) — it is not a data verb and returns no contract payload.
- **Backend-profile reads/writes.** The old `profiles get/apply` engine verbs
  are gone; the backend-profile grid now belongs to Worktree Manager's own
  control plane rather than this engine contract.
- **Internal helpers** the engine does not expose as `--json` verbs.

## See also

- [picker.md](picker.md) — the operator walkthrough of the front-end.
- [cli-reference.md](cli-reference.md) — the full verb catalog.
- Effort: `efforts/active/copilot-extensions/installer-configurator/` — the
  Phase 6 design (the binstub seam, DQ7/DQ8/DQ9) this contract serves.
