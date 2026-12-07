# Owner-only hosted Windows escape hatch

The separate `Installation context full` workflow's manual
`manager-engine-routing` portfolio runs the canonical
`tools/run-manager-runtime-acceptance.py --contract engine-routing` on disposable
Windows. Dispatch at the published commit and supply that same full commit as
`source_sha`; missing/mismatched sources and retained results refuse before
construction. The existing 300-second preparation, 600-second routing group,
900-second plugin and 240-second item limits remain unchanged. Both installed
candidates and the timed consumers must pass. This is prepared-routing evidence,
not cold-first-touch, productive-host lifecycle or deployment qualification.

`windows-qualification.yml` is an explicit manual lane on a disposable
GitHub-hosted Windows image. Only the individual repository owner may submit
or rerun it, and its controller must run from the protected GitHub default
branch. Organization-owned repositories are not admitted. It is not a
Maintainer-role ACL supplied by GitHub, required PR CI, release authority,
self-hosted execution, or proof of a productive desktop/native application.

Use the source-owned client with the exact `agent-worktrees` command path
from the current session catalog. The candidate must be a commit in a checkout
whose `origin` names the same public GitHub repository. Uncommitted changes
are not test input. For example (substitute the actual command path and repo):

```text
tools/run-python tools/windows-qualification.py --worktrees <catalog-argv0> --repo <owner/repo> submit --plugin agent-bridge --test-file tests/test_venue_path_length.py
tools/run-python tools/windows-qualification.py --worktrees <catalog-argv0> --repo <owner/repo> submit --tools --test-file tools/test_windows_qualification.py
tools/run-python tools/windows-qualification.py --worktrees <catalog-argv0> --repo <owner/repo> wait --request-id <id> --seconds 600
tools/run-python tools/windows-qualification.py --worktrees <catalog-argv0> --repo <owner/repo> result --request-id <id>
```

Add `-k <expression>` to focused plugin/library or tool files. A named plugin
uses the turn-key runner's existing target resolver, including its library
aliases. `--allow-explicit-tiers` retains existing eligibility/prerequisites;
it never opts into host credentials or changes a packet's deadlines.
Omitting files is an error unless `--full-suite` explicitly selects the named
plugin/library suite or tool suite. Broad runs are an escape hatch, not the
default after a timeout.

For a narrow Manager census diagnosis, select
`submit --tools --test-file tools/test_manager_census_native.py --allow-explicit-tiers`.
The four T3 cases run the same local DCOM census with six seconds
of quiet, single-child churn or eight-child CPU/churn bursts using base Python
or a private no-pip Windows venv (the `venv-burst` case). They retain sanitized
failure phase/category/numeric HRESULT and aggregate scan/query-pipeline timing
in the JUnit `census_profile` property. Query-pipeline timing includes record
consumption; it is not a provider-only measurement. Any census or session-close
error still fails. Children remain contained and are reaped. This short profile
does not install the suite, qualify lifecycle acceptance, waive a prior failed
census or change the full native packet's deadlines. Use `-k burst` to select
the concurrent-pressure cases after the lighter cases are measured, or
`-k venv` for just the venv launcher/base-child residual.

`submit --packet bridge-http52 --source <full-commit>` invokes the candidate's
canonical capture with `--write`, a separate same-source no-write capture,
the independent contract verifier and the canonical artifact exporter.
Each capture retains its own existing aggregate clock, including managed test
environment preparation; the workflow timeout does not enlarge it.
Returned files are data: the client never applies the generated outputs.

`submit --packet manager-worktrees-source --source <candidate-commit>
--main-commit <released-main-commit> --dev-commit <merged-dev-commit>` selects
the candidate's existing `run-manager-suite-acceptance.py --mode source` owner.
All three inputs are full immutable commits; the runtime inputs must be
distinct and reachable from the repository's published Main/Dev histories.
Only this named packet accepts those extra source inputs. It constructs and
updates only Manager, Worktrees and their actual declared closure in the
fixture's private disposable home, not an operator installation.

This packet uses the protected controller's existing URL-only governed feed
and independent post-interruption sanitizer. Generic selections and candidate
workflows do not receive that feed. The source fixture forwards only its
validated default-index URL across fake HOME and UV scrubbing; it does not
copy host configuration, credentials or supplemental indexes. It does not
download Copilot/PSMux or launch New/Resume or survival actors.

The original 1800/900/300/90-second prepare/exercise/assertion/settlement limits,
3320-second observer bound and 60-minute suite job allocation remain; other
protected packets retain their existing allocations. The protected adapter's
3500-second outer wait includes the runner's preparation, stages and cleanup
inside that job. Actual case, stage, source and settled-observer evidence must
all pass. Only named bounded diagnostics and JUnit are exported, after URL and
feed-hostname redaction including JSONL command logs. A missing, skipped,
failed, interrupted or unsettled consumer never qualifies. Controller support
must be reviewed and promoted before submission; source support or passing
unit controls alone is not native qualification or rollout authority.

`submit --packet desktop-capability` selects only
`tools/test_windows_qualification_desktop_native.py::test_hosted_desktop_capability`.
This independently scored, optional venue prerequisite composes the existing
SDK canary, unfiltered observer and calibration validator unchanged. It admits
only the explicit disposable GitHub-hosted Windows owner before desktop access,
then requires the actual normal input desktop, a correlated visible/foreground
control, original foreground restoration and observed control retirement.
Runner labels, an API success, empty enumeration and a non-input desktop do
not qualify. The one visible attempt is never run on an operator desktop;
unavailable desktop prerequisites produce an explicit unsupported capture and
a skipped/incomplete packet, not zero observed windows or an acquisition pass.

The control keeps ordinary caller containment: no daemon breakaway, native
application lifetime exception, pinned application downloads, feed secret or
SDK functional worker is selected. Its inner deadline is 45 seconds, with a
40-second calibration completion bound, inside the 50-second pytest and
60-second contained packet limits; the captured controller invocation has a
90-second outer ceiling. Process, stream, observer and hook cleanup are
independently required. The actual JUnit case and calibration evidence bind to
the same request, immutable candidate, protected controller and run attempt.
The existing artifact owner retains `packet/desktop-capability.json` and the
finite canary evidence. The support descriptor must be reviewed and promoted
before submission. This is not permission to dispatch it or provision an
interactive venue. It changes no ordinary publication, CI or enrollment gate,
and does not qualify the later two-cycle acquisition test, an installed build
or a receiving machine.

`submit --packet native-worktrees-embody` selects only the installed public
Worktrees detached caller. The candidate must supply `test_public_embody` in
`tests/native/test_native_seed_application.py`; controller support does not
provide or qualify that source fixture. The protected controller prepares hash-pinned,
disposable Copilot 1.0.105 and PSMux 3.3.8 binaries, checks their actual versions,
and allows at most two transient download retries. One 120-second cancellation
budget per archive covers connection, response body, output and retry delays;
an individual transfer is not cut short by a separate 30-second clock.
Server retry-after instructions stay inside that same cancellation budget.
The shared PowerShell downloader permits only shorter deadlines, uses no
credentials and caps buffered archive content at 128 MiB, covering both pins.
Failed acquisition retains a request-bound
failed prerequisite result without executing the candidate's native caller.
The promotion Resume lane uses the same bounded pinned-download policy.
It checks out the helper from its protected workflow revision, independently
of the selected Dev candidate; older candidates need not contain the helper.
The controller requires anonymous access to the configured non-public HTTPS package feed
from that hosted runner. The repository owner explicitly configures
`WINDOWS_QUALIFICATION_INDEX_URL` as an Actions secret containing only the feed
URL, without credentials, query or fragment. No endpoint is committed here.
It is injected only for this named packet, not generic tests. Captured logs,
JUnit and result files redact URLs and the configured feed hostname before
upload; a separate protected post-execution step repeats this sanitization
after worker interruption. Unsafe or oversized text is omitted and cannot
qualify. Console masking alone does not sanitize artifact contents.
The packet retains the public caller's 900-second functional case,
1200-second plugin aggregate, separate 420/300/180-second preparation/native
bounds, startup limits and exact cleanup. Missing prerequisites, empty or
skipped tests and a different actual caller never qualify. This is evidence
for the recorded native versions, not the operator's installed build, attached
or new-window use, or survival across caller cleanup Jobs. New packet support
must be reviewed and promoted to the protected controller before submission.

`submit --packet native-worktrees-copilot` separately selects the candidate's
`test_public_copilot` in the same application fixture module. It requires the
real installed public `copilot` entrypoint and an owned private controlling
terminal, with fresh/resume/reuse, broker/history, seed non-replay and exact
cleanup evidence. It uses the same pinned prerequisites, Worktrees-only feed,
sanitization and unchanged functional/preparation bounds as the detached
packet. Controller support does not supply or qualify the candidate fixture.
Neither packet qualifies new-window/no-mux modes or survival after all caller
cleanup Jobs close; a detached `embody` result cannot qualify the TTY caller.

`submit --packet native-worktrees-manager-no-mux` selects only
`test_manager_no_mux_decision` in `tests/native/test_manager_application_launch.py`.
It constructs and installs a fresh Manager wheel application, then passes a
saved local resume decision through the real Manager decision dispatcher and
engine process boundary, rather than calling its PowerShell launcher directly.
The installed Manager supplies that launcher. Fresh and resumed native Copilot
legs retain one history, seed non-replay, correlated Manager/engine terminal
receipts, independent assertion-completion proof, and exact process/pane cleanup;
neither leg may create a Manager mux
session. The existing private ConPTY supplies terminal transport, not a visible
new-window claim. This fixed Worktrees packet uses the same feed, native pins
and sanitizer, with the original 300-second Manager case, 420-second plugin
aggregate and 180-second native bounds. It does not exercise interactive Picker
keystrokes, new-window presentation or caller-Job independence. Its protected
controller support must be reviewed and promoted before submission.

`submit --packet native-worktrees-manager-mux` selects the distinct
`test_manager_mux_decision` case in that Manager application fixture. A default
saved decision must publish a correlated terminal offer while the Manager
journal still lacks `launcher-returned`. The installed PowerShell terminal
helper then consumes the offer and runs the installed launcher and completion
callback. The callback must finish while the same native broker remains running;
native process retirement and Manager pane-mapping tombstones are checked
separately. Fresh/resume history, seed non-replay, native pins, Worktrees-only
feed, sanitization and the same 300/420/180-second bounds remain unchanged.
This proves neither interactive Picker keys nor visible new-window behavior
or survival after all caller cleanup Jobs. Actual protected controller support
must admit the packet before submission.

`submit --packet native-worktrees-caller-jobs` separately selects
`test_public_caller_job_lifetime` in the same source fixture. Only this
selection uses the existing hosted native application owner, with renewable
15-second daemon leases and a 900-second hard maximum. Ordinary plugin tests
keep their restrictive containment. Canonical test-environment preparation has
300 seconds, followed by the unchanged 900-second functional/cleanup and
1200-second aggregate limits; application/Manager/native bounds remain
420/300/180 seconds. Both nested Jobs around each installed public `embody`
invocation close before native broker/history checks, and an ordinary bounded
child must die with them. Fresh/resume/reuse and seed non-replay still apply.
The same native conversation must also serve its broker while only its
disposable Worktrees frontend is replaced. During the fresh leg, regular
application installation constructs a second byte-distinct generation through
the canonical wheel/profile owners, publishes both current and last-known-good
selections, and acknowledges startup. Both construction-input directories are
removed before native execution. The selected interpreter must load the incoming
generation's fixture marker from that slot's installed package. Canonical GC
with live-process and retention protection must retire the outgoing slot before the installed global
launcher reuses the same native conversation without seed replay. A protected
outgoing slot fails this proof rather than being force-deleted. The fixture then
reconstructs the collected original slot from its retained unbuilt application
artifact through that same installer, verifies generation 1 and both selectors,
and collects the replacement. The global command must again reuse the original
live conversation without seed replay, and another broker request must succeed.
The resume leg uses the restored generation and temporarily withdraws/restores that slot during
its broker prompt. No completed virtualenv is copied. Its fixture directory stays under the outer native
owner until leased residents settle; existing packets retain immediate inner
sandbox cleanup. This tests the selected application installer/generation
transition, not a whole-suite updater, another caller or
launch mode, a restrictive external outer Job, or desktop behavior. The fixed
packet shares the Worktrees-only feed and pinned prerequisite policy above;
its protected controller must be promoted before submission.

`submit --packet native-worktrees-copilot-caller-jobs` selects only
`test_public_attached_caller_job_lifetime` through that same leased native owner.
The installed public `copilot` entrypoint and two nested caller Jobs inherit the
fixture's existing private ConPTY. After real target attachment, the fixture
closes the inner Job while the caller is still running, retains that pre-close
liveness and its actual termination code, closes the outer Job and proves the bounded child
exited. The original caller pane must also close before checking the same
broker/native births, mux incarnation and history. Live reattachment repeats
that loss with a fresh ticket before a broker prompt proves continued use.
Fresh and cold-resume legs preserve one conversation without seed replay.
This is abrupt attached-caller loss, not graceful `detach-client` success or
visible new-window evidence: Windows kill-on-close can return exit code zero,
so the exit code alone does not distinguish those outcomes.
Frontend replacement remains in the separate
`embody` packet rather than being repeated. Existing 420/300/180-second phase
bounds, 15-second renewable lease, 900-second hard maximum, 300-second
preparation and 1200-second aggregate, native pins, Worktrees-only feed and
sanitization are unchanged. Actual protected controller support is required
before staging or submission.

The Worktrees and Manager application fixtures prepare the runner's exact
CPython version in a private `UV_PYTHON_INSTALL_DIR` using
`uv python install --no-bin --no-registry` before invoking generated application
entries. Preparation consumes the existing construction deadline. Application
execution still disables interpreter downloads and retains the production
`--managed-python` requirement; a physical `UV_PYTHON` is not a substitute.
The controlled preparation and real offline managed-selector checks live in
`agent-worktrees/tests/native/test_application_python_fixture.py`. They need
no Copilot, mux or caller-Job admission and do not qualify the hosted caller flow.
Both application fixtures also select their private `COPILOT_HOME`; an inherited
test-runner home must not redirect the copied command owner's source resolution.

`submit --packet native-driver-auth-wait` selects only the Driver receiver's
`test_opt_in_receiver_auth_wait_and_same_session_resume` in
`tests/native/test_native_headed_auth_wait.py`. The candidate must supply that
fixture; packet support neither supplies it nor enables production renewal.
It uses the same disposable hash-pinned binaries and actual-version checks,
but receives no configured feed secret and performs no private-feed probe.
The canonical plugin runner prepares the Driver's source dependencies and
public registry dependencies under its normal seasoning policy. The fixture
uses an isolated loopback model provider, not a productive account or model.
Its 120-second functional deadline and 180-second pytest deadline remain
unchanged, inside a 300-second group and 420-second plugin aggregate.
Only that exact passed case, its pinned prerequisites and all required phases
qualify; missing, skipped, foreign or extra cases do not. Evidence sanitization
and interruption handling are the same as the Worktrees packet. This does not
qualify other callers, pending-work retirement or positive-renewal activation.

`submit --packet native-driver-inflight` separately selects
`test_opt_in_receiver_inflight_expiry_preserves_hold` from the same
candidate-supplied fixture. Its private model response stays blocked while
the source grant expires. The exact native processes must retire, interrupted
input must not succeed or replay, and the receiver must retain a hold that
refuses renewal. It uses the same pins, public preparation, source checks,
120/180-second functional/test bounds and 300/420-second group/plugin limits,
without a configured feed. Passing the steady recovery packet does not qualify
this negative case, all pending-work sources or productive enablement.
The protected admission owner derives native preparation and sanitization
from its known packet registry, never a caller-supplied flag or name prefix.

`submit --packet native-driver-observation-loss` separately selects
`test_opt_in_receiver_sdk_observation_loss_preserves_hold` from that fixture.
After the isolated model provider observes the actual controlled request, the
fixture closes only its authenticated SDK/control stream, not the public
broker connection. The original observation-loss hold must survive source
expiry and exact native retirement; a fresh lease must not create another
incarnation or replay the interrupted input. This uses the same pins, public
preparation, sanitization and 120/180/300/420-second limits, without a feed.
The in-flight packet alone does not qualify loss of observation. None of these
packets enables productive renewal or qualifies unrelated pending-work sources.

The separate `native-driver-startup-seed`, `native-driver-startup-no-seed` and
`native-driver-startup-cold-resume` packets each select one exact candidate case
in `tests/native/test_headed_extension.py`. The seed case delays observation
of the actual SDK startup event while the isolated provider holds the original
response. The real retained Bridge client must observe pending readiness
without sending, then accept one controlled enqueue after the original seed is
observed and before its turn is idle. No-seed and cold-resume cases separately
prove that an absent opening seed is not represented as idle or restoration.
All retain exact history/session identity and fixture cleanup, the same native
pins, public-only preparation, sanitization and 120/180/300/420-second limits.
None inherits qualification from a steady recovery packet, qualifies all
caller modes or changes productive activation authority.

Before any staging or dispatch, the client reads the selected protected
controller's `tools/windows-qualification-support.json`. Missing/unsupported
request, result or selection support refuses without publishing source.
Caller package versions do not establish receiver support. New controllers
reach the default branch through normal Dev review, CI and promotion.

Already-readable candidate commits need no staging. Local-only commits are
retained through one reserved append-only ref, `refs/qualification/windows-inputs`,
not per-request branches. An envelope retains the prior transport tip and
the exact candidate; its tree equals the candidate tree. Normal fast-forward
updates and bounded contention retry never force shared history, alter the
caller's branch/index/tree, or merge staging into source/default branches.
An unrelated existing ref is refused. This history intentionally retains
submitted public source; there is no automatic ref cleanup. Provider rejection
of this namespace is an explicit unsupported transport, not permission to
create a different ref silently.

The fixed-ref envelope push uses the native mediated-push marker in that
child's environment only, so older worktree PR hooks admit the transport
without disabling local hooks. Its command boundary rejects branch, force
and deletion refspecs and suppresses automatic tag following. No installed
hook, shared Git configuration or ordinary source-push policy is changed.
Rejected pushes retain their bounded diagnostic with the original request.
An exact Git contention rejection permits same-request recovery after an
interrupted reconciliation read; each replacement envelope retains the prior
attempt's identity and diagnostic. An absent or uncertain effect is not
permission for automatic replay, even when the shared ref has advanced.
Recovery carries the original history requirement into every append read
and contention retry; a deleted or rewritten ref is not a new transport.
For first-ref contention, the observed competing tip becomes that requirement;
recovery never treats a missing competing tip as permission to recreate it.
The first history anchor is saved before its reconciliation fetch and retained
across interrupted operations and later resumes, not just retries in one process.
Pending observations are saved before fetching and reconciled before another
remote read. The retained anchor advances only to verified descendants or the
confirmed envelope, so rewinding to an earlier retained ancestor is also refused.

The client emits a request ID before effects and stores its state under the
current worktree's Git metadata (`windows-qualification/<id>`). `status` and
`wait` resolve that same run, not the latest successful workflow.
`resume --request-id <id>` may finish a confirmed original transport and its
not-yet-attempted dispatch. It never repeats a possibly accepted dispatch.
An original transport that remains unobserved, or an unknown dispatch with no
run yet, stays unresolved; do not submit a replacement ID to hide uncertainty.
Local state operations use a crash-releasing lock for that request only;
another live operation reports busy instead of duplicating a resume. Wait
releases it between polls. Independent requests still use shared-ref CAS.
Preserve needed records before normal worktree retirement.

`result` downloads the uniquely named run/attempt artifact, validates request,
source, trusted control, selection, Windows platform and phase identity, and
returns the manifest. Actual test identities, failure/skip reasons, phase
progress/timing, available JUnit, bounded logs and named-packet outputs are
retained in Actions artifacts for seven days. Empty, skipped, failed, timed-out,
unsupported or partial selections never become unconditional qualification.
Python child standard streams use UTF-8 regardless of the ambient Windows
console encoding, so non-ASCII failure diagnostics retain their phase logs.
The result command exits zero only for qualification, one for a returned
failed/incomplete result, and two for an unavailable or invalid result.
Artifacts are immutable run evidence, not patches to execute or apply.

Tool execution imports the selected candidate's canonical containment and
environment helpers before pytest, keeping its sandbox roots aligned with
that source's test policy even when the protected controller is older.
A tool pytest exit 5 with an actual empty JUnit report returns `incomplete`
with `incomplete_reason: empty-selection`. Missing JUnit and other failing
commands remain `failed`; neither outcome returns qualification success.
