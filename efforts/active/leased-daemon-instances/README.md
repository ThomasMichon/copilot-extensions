# Leased Daemon Instances

- **Slug:** `leased-daemon-instances`
- **Repo:** copilot-extensions
- **Branch(es):** Dedicated integration branch; reviewed proposal before source changes
- **Created:** 2026-10-23
- **Status:** Active
- **Original scope completed:** 2026-10-25
- **Source:** #8720 (original implementation merged); compiler-free amendment
  reviewed in #9120; Linux replacement merged in #9129, PowerShell instance
  adapter merged in #9628; remaining Windows launchers open
- **Vision:** `visions/plugin-services/README.md` - `attributed-daemon-instances`
- **Umbrella issue:** #8403
- **Cold foundation dependency coordination:** #7758, for the existing #9026 contribution

## Goal

Complete the original cold contract across required bootstrap/lifetime owners
through merge. This bounded cold-foundation dependency preserves interpreter-free
admission/acquisition and the existing caller-Job loss guarantee; it does not
change ordinary foreground-update or independently accepted service ownership.

Retain attributable custody for every shipped daemon and safe disposable
instance lifetime under the unchanged Guiding Intent below. The
[current lifetime amendment](../source-managed-runtime-installs/update-service-lifetimes.md)
requires finite update helpers to remain caller-owned while accepted production
startup and daemon/runtime custody transfer to an independent lifecycle owner.
Existing lease durations and production no-expiry semantics are unchanged.

## Guiding Intent

Every shipped daemon launch has attributable instance custody, including
source-only, native-supervised and container entrypoints. Explicitly disposable
host-side test instances cannot become permanently orphaned merely because they
use independent state roots. Production election, cutover and recoverable-work
ownership remain with their existing lifecycle owners.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Integration owner | Plan, public coordination, contract integration, validation and PR stewardship | #8403 |
| Shared process owner | Common instance/lease/cleanup substrate and native bindings | Integration owner |
| Caller owner | Complete daemon-entrypoint census, caller migration and coverage guard | Integration owner |
| Installer owner | Normal install/update reconciliation adapters | Integration owner |
| Cold foundation implementer | Bounded pre-interpreter bootstrap receiving support, consumer integration and qualification; not the remaining compiler-free campaign | #7758 |

## Coordination

- **Topology:** One integration branch with non-overlapping source slices.
- **Host (owns PRs):** Integration owner.
- **Delegates:** Shared process, caller and installer owners; no independent
  commits, publication or deployment from delegated slices.
- **Handoff:** Return bounded source/test results to the integration owner;
  preserve original instance IDs and unresolved lifecycle effects.
- Public artifacts remain generic. No downstream-private runtime, session,
  machine, test-directory or incident identifiers are required.
- The complete #8403 contract remains with the integration, shared-process,
  caller and installer owners above. The earlier campaign KEEP OPEN judgment
  compared the then-Draft, unimplemented original scope; it is not a permanent
  prohibition on reviewed whole-contract tracking supersession. The current
  compiler-free amendment and its remaining acceptance stay unfinished.
- #9176/#9183 retain proposal and lab-consumer ownership, not shared lifecycle
  source or resource custody. Their latest coordination reuses the existing
  contained diagnostic route and does not require another lifecycle framework
  before that experiment. Generic retained-work integration remains optional
  under the existing owner; ordinary test expiry and production lifetime do
  not change.
- Any separate #8403 tracking retirement follows reviewed direct receiving and
  complete current source/receiver readback. It does not complete this effort,
  release an actual claim or retained artifact, or authorize native execution,
  cleanup, installation or rollout.
- The separately assigned cold-foundation dependency uses coherent prerequisite
  PRs against `dev` through the same shared-process and foundation owners. It is
  not a delegate modifying another owner's integration branch, a replacement
  coordinator, or a transfer of the remaining CF8403-P1/P2 work. Its completion
  does not close this effort or the parent P4bD/P4bP/V8 gates.

## Context

The read-only census found shared Python launchers, Python-free native
launchers, raw detached paths, double-fork entrypoints, native supervisors,
standalone services and test fixtures. Instrumenting `spawn_daemon` alone would
leave bypasses. Existing root-local singleton and runtime-retention leases do
not provide cross-root disposable-instance discovery.

Existing lifetime, installation-cell, process-identity, construction, retention,
native-supervisor and cutover owners remain authoritative. Shared registration
must not require a running sibling service or a particular installation venue.
This extends the service-model vision and the lifecycle-supervision pattern;
it is not a change to the meaning of singleton supersession.

## Request

The operator proposed:

> Should we consider forcing those installs to be tracked somehow, annotated with "lease" markers, and then have them get garbage-collected by future normal installs?

After accepting the shared instance-lifetime design:

> Agree. Let's get this added consistency across all daemon launches

The operator confirmed the effort slug and these defaults:

> 10-minute renewable lease; 4-hour hard maximum
>
> Note that if an agent runs a test, and in the middle of the test does an ask_user tool call, it could be waiting for a day while the tests is still running in the background. If only hands-off tests make these then the 4 hour max lifetime is good

The shared design was agent-proposed and operator-accepted: distinguish
ephemeral instances from installed versions; retain owner and exact process
identity; limit deletion to declared disposable artifacts; preserve production
cutover; use installer reconciliation as a backstop rather than the primary
cleanup mechanism.

The original Python-free Linux choice was a prebuilt helper with explicit
source builds. The operator's 2026-10-26 requirement supersedes that choice:
no native code in the repository and no compilation at the build/release or
device end. The complete verbatim requirement and cross-owner acceptance live
in the [compiler-free execution amendment](../lean-runtime-dependencies/compiler-free-execution.md).
This effort retains shared daemon-instance custody while replacing its
compiled implementation with thin shell entrypoints and standard-library
Python. Original completed phases remain historical evidence, not proof of the
replacement.

The operator's 2026-10-27 clarification uses setup-provided Python from normal
PATH resolution, without interpreter signature, registry or physical-path
attestation. The linked amendment owns that prerequisite and setup-hygiene
boundary; process identity, leases, Job containment and safe cleanup retain
their existing owners and guarantees.

On 2026-12-05, after the current native cold-foundation run reached the
pre-interpreter daemon-instance boundary, the operator selected:

> Complete the original cold contract across required bootstrap/lifetime owners through merge (Recommended)

The original cold contract was selected instead of requiring setup-prepared
Python or retaining the contribution unmerged without native lifetime support.
The scope includes the necessary existing bootstrap/lifetime source owners and
normal review, qualification and merge. The setup-provided Python contract
remains the normal general-purpose route; the bounded cold phase must not become
a fail-open fallback when an arbitrary caller lacks Python.

## Scope Approvals

The 2026-12-05 cold-foundation source/qualification scope retains the original
24-cell Windows/Linux portfolio, maximum of five Windows cells, 900-second
case/aggregate including cleanup, 1080-second runner, 35-minute job and 2 GiB
temporary-storage bounds. Preserve all original custody and caller-loss
assertions. No host update, service rollout, credential/access change, elevation,
unrelated harness maintenance or resource-custody transfer is included.

## Plan

- [ ] Qualify the existing instance/admission/retention handoff for independent
  service startup versus cancellable update helpers. Preserve source, native
  supervisor, container and test-purpose custody rather than adding an owner.

### Phase 1 - Reviewed contract

- [x] Claim #8403 and inventory shared, direct, native-supervised, standalone
  and test-fixture daemon launch paths without runtime effects.
- [x] Review and merge this proposal and its governing intent before source
  implementation.
- [x] Record the complete callable-scoped launch census as a checked contract,
  distinguishing residents, supervised service children, finite workers,
  caller-contained tools and venue-owned agent bodies.

### Phase 2 - Shared instance custody and finite test lifetime

- [x] Add one service-independent shared instance inventory outside disposable
  state roots. Reserve before detached creation; bind actual process-birth
  identity and startup admission before application work/readiness.
- [x] Cover direct/native-supervisor startup as well as launcher wrappers.
  Source provenance is supported without pretending a source launch is an
  installed production generation.
- [x] Track production instances without introducing a production expiry or
  replacing singleton, cutover, supervisor or recoverable-work authority.
- [x] Require explicit ephemeral-test ownership and purpose. Unattended tests
  default to a renewable 10-minute lease and 4-hour hard maximum.
- [x] Require an explicit pause-tolerant lifetime for interactive tests; do not
  silently apply the unattended maximum to a test waiting for human input.
  Renewal belongs to the test lifecycle owner, not agent-turn activity.
- [x] Enforce expiry independently of the launching command, including its
  abrupt disappearance. Preserve contained-test suppression and existing
  Windows outside-Job adoption/uncertain-outcome rules.
- [x] Reuse native birth identity and per-instance mutation custody. Avoid a
  second coordinator, cryptographic admission chain or capacity scheduler.

### Phase 3 - Complete caller and installer integration

- [x] Integrate all shipped resident/service startup paths and shared
  Python/PowerShell/Bash launchers, including managers, standalone services and
  explicit test fixtures. Preserve Python-free native launch capability.
- [x] Include the Linux kernel helper in supported release artifacts; compile
  explicitly for source builds, never implicitly on normal daemon startup.
- [x] Add a mechanical coverage guard that refuses new unclassified bypasses;
  comments or containment flags alone do not establish instance admission.
- [x] Add finite, explicit reconciliation to admitted normal install/update
  paths, including healthy/reuse returns. No destructive import, status,
  session-start or resolver sweep.
- [x] Reclaim only expired, explicitly disposable instances through the same
  cleanup owner: verify process identity, confirm stop, then settle exact owned
  runtime artifacts. Unknown custody, reused PIDs, live protected work, changed
  paths and unsafe filesystem indirection hold with diagnostics.
- [x] Preserve source checkouts, installed code slots, retained proof files,
  unrelated entries and unsettled cleanup evidence. Partial cleanup remains
  resumable under the original instance identity.
- [x] Update owner documentation, distribution/vendoring declarations and
  changefiles for actual affected consumers.

### Phase 4 - Qualification and completion

- [x] Run the validation plan, publish the source PR and resolve substantive
  review/CI findings through merge.
- [x] Update this effort from actual merged results; resolve every plan and
  validation item before setting Done and finalizing.
- [x] Report source/release/installed state separately. No runtime rollout is
  authorized by this implementation request.

### Phase 5 - Compiler-free shared lifecycle amendment

- [x] Review the governing compiler-free vision and
  [complete amendment](../lean-runtime-dependencies/compiler-free-execution.md)
  through the existing #8403 owner (#9120).
- [x] Reuse shared Python reservation, schema, locks and identity operations;
  replace Linux C supervise/cleanup and preserve owner-loss, lease/hard maximum,
  subreaper descendant settlement and exact-artifact behavior.
- [x] Establish the shared compiler-free original-shell custody prerequisite
  through the installation-context SDK (#9354), including its complete bounded
  44-case native Windows packet. Instance admission/expiry migration below
  remains a separate implementation and qualification boundary.
- [x] Qualify the compiler-free PowerShell instance adapter and its changed
  source archive: 60 native instance, three installer and 44 SDK cases pass
  with exact source, desktop and retirement reconciliation. Merged in #9628
  after current-head approval and required CI; see the implementation journal.
- [ ] Migrate the remaining thin shell and PowerShell daemon/owned-process
  entrypoints through
  setup-provided PATH Python without interpreter attestation; preserve Windows
  process/Job and uncertainty contracts.
- [x] Land the bounded compiler-free finite owned-process source through #9687;
  the complete native and compiler-free construction gates remain open.
  Continue through the [shared non-UI preparation journal](../lean-runtime-dependencies/journal/2026/11.01%20non-ui-process-safety.md).
- [x] Remove canonical C, all distributed copies and native build/export hooks,
  regenerating consumers through their normal owner.
- [ ] Complete actual compiler-free construction and lifecycle qualification,
  update current docs and journal reviewed merged results.
- [x] Land atomic TokenUser-owned private inventory creation and qualify the
  four actual Windows SDK owner, binary and concurrent-cold-cache selectors
  through reviewed source #9956.
- [x] Qualify the retained PowerShell and Git-Bash Manager callbacks with the
  reviewed creator in a canonical complete candidate; preserve the same-user/different-TokenOwner
  boundary, existing-path admission and borrowed runtime anchors. See the
  [ownership journal](journal/2026/11.02%20private-inventory-ownership.md)
  and the existing #7028 consumer report. This closes the callback bug proof
  only; the application owner's complete source publication and broader
  construction/lifecycle qualification remain open.

#### Direct remaining-source contract from #8403

- [ ] **CF8403-P1:** Complete the source-only outside-driver, PowerShell
  adapter and non-owning process stage through the existing containment owner.
  Preserve that owner's root, clock, resource limits and final settlement
  checks. Source preparation is not functional/desktop, native-process or
  installed acceptance.
- [ ] **CF8403-P2:** Complete the remaining thin shell/PowerShell entrypoint
  migration and actual compiler-free construction/lifecycle qualification.
  Use setup-provided PATH Python without native repository code, build/release
  compilation, on-device compilation or interpreter attestation. Preserve
  kernel birth identity, owner/lease lifetime, production non-expiry,
  renewable ten-minute/four-hour unattended bounds, the explicit interactive
  exception, descendant settlement, protected work and exact-artifact cleanup.
  Missing platform capability refuses explicitly, never through PID-only or
  fail-open substitution. Source, supervisor, container, caller and installer
  custody remain distinct.

The local rows below qualify this remaining contract, not the historical
compiled implementation or the separate retained-work proposal.

| Local row | Required evidence |
|---|---|
| CF8403-V1 | Exercise each source-only outside-driver, PowerShell adapter and non-owning stage under the same containment owner, root, clock, resource limits and final settlement. Record source-only results without crediting native, desktop or installed behavior. |
| CF8403-V2 | Requalify the actual remaining compiler-free entrypoints and construction/lifecycle consumers against every P2 identity, lifetime, descendant, protected-work, capability-refusal and exact-artifact condition. Preserve Windows Job/uncertainty controls and explicitly unavailable lanes; earlier compiled-helper, bounded adapter or synthetic-consumer results do not prove the full replacement. |

### Phase 6 - Bounded pre-interpreter foundation lifetime

This is the agent-recommended implementation of the newly captured cold scope,
not completion credit for Phase 5 or the parent's ordinary foreground migration.

- [x] NCB0: Review and merge the [bounded receiving proposal](#native-cold-foundation-receiving-proposal)
  before implementation (#15496).
- [x] NCB1: Extend the existing shared instance owner with an explicitly selected,
  finite pre-interpreter bootstrap receiver. Preserve the canonical reservation,
  process identity, lease, mutation, expiry and uncertain-outcome owners; leave
  the ordinary prepared-Python backend unchanged.
  The receiving implementation and focused controls merged in #15500. Consumer
  adoption and complete cold-installation qualification are recorded below.
- [x] NCB2: Expand the paired prepared receiver before migrating the fixed
  foundation/first-use callers. Retain the same instance and process when
  transferring to the prepared Python guard before ordinary installation or
  any general-purpose resident work.
  The provider expansion merged in #15500 before the explicit cold launcher
  and first-use/foundation adoption in #9026. The same-process/instance handoff,
  actual caller loss and complete original native portfolio are qualified.
- [x] NCB3: Qualify the focused protocol/lifetime controls and the complete
  original current-source portfolio, then merge the consumer contribution.
  Record source, containing release and authorized installed state separately;
  broader compiler-free and parent completion gates remain open.
  #9026 merged to Dev as `9105feb228a4a2a2ecdd8c9e9fdb87ce823ad36e` after all
  24 cells passed at its final source. No containing Main release or installed
  rollout is claimed.

## Validation Plan

- [ ] Apply the relevant [L1-L4 identity/lifetime controls](../source-managed-runtime-installs/update-service-lifetimes.md#validation-and-completion)
  without weakening lease expiry or fixture containment. A service-owned Job
  is not automatically a caller-owned termination scope.

- [ ] Review and complete the compiler-free amendment below, preserving every
  original process/lifetime/artifact guarantee without native compilation.
- [ ] Requalify the actual compiler-free implementation and consumers; retain
  original results as historical, not current replacement acceptance.

- [ ] **CF8403-G:** Complete BOTH CF8403-P1 and P2 AND both local CF8403-V1/V2
  rows together with the existing applicable identity/lifetime and compiler-free
  validation above. Keep the original first Plan and first global Validation
  gates, every existing owner and actual source/resource hold intact. Reviewed
  tracking intake is not this technical acceptance.

- [x] **NCB-V:** Complete NCB0-NCB3 against the
  [cold receiving controls](#cold-receiving-controls), retaining the original
  case roster, native owner and resource/cleanup bounds. A reservation, launch
  acknowledgement, source-only check or prepared-runner test is not cold
  installation acceptance.

- [x] Pure tests cover reservation/admission/renewal/expiry, production
  non-expiry, interactive-policy refusal, concurrent mutation, PID reuse,
  malformed/foreign records, safe paths and unknown-outcome holds.
- [x] Actual contained native-process tests prove discoverability across
  isolated roots, expiry after caller loss, exact-process stop, descendant
  settlement and protected/unrelated-instance preservation.
- [x] Real consumer checks cover fresh install, repeat install, healthy/reused
  runtime, update, missing registry, permission failure and interrupted cleanup
  without changing the selected production generation.
- [x] Shared fixtures exercise Python and Python-free native protocol parity.
- [x] Actual built-artifact tests find and execute the packaged native helper
  without a runtime compiler; source-build tests make compilation explicit.
- [x] Extend an appropriate clean-room scenario with synthetic inputs; record
  exact supported lanes and explicit reasons for unavailable ones.
- [x] Windows launch qualification retains zero visible windows/focus changes
  from a windowless parent and verifies caller-Job cleanup behavior.
- [x] Measure incremental launch/reconciliation work; no whole-machine process
  scan, synchronous export or new per-request helper service is introduced.
- [x] Run affected consumer tests, headless/coverage guards, installer contract,
  documentation checks and the repository's required change-scoped gates.

## Proposal

Proposal #8433 and implementation #8720 completed the original shared ownership
and caller/installer integration. The compiler-free amendment cleared review
and merged in #9120; the Linux replacement merged in #9129. Windows replacement
and full compiler-free requalification remain open.
The journal distinguishes actual supported-lane proof from unavailable
hardware, dependency and production-venue lanes; those are not claimed as
exercised. Release promotion and installed rollout are separate, and no
runtime rollout was authorized or performed.
The compiler-free SDK custody prerequisite subsequently merged in #9354.
Its native packet does not replace the retained compiled PowerShell
daemon-instance entrypoint or qualify its admission, expiry and reconciliation.
The subsequent instance-adapter migration and its fresh 107-case qualification
merged in #9628. The retained daemon/owned-process launchers and complete
compiler-free construction/lifecycle qualification remain open.

### Native cold foundation receiving proposal

The reviewed, CI-passing source in
[run 47543277465](https://github.com/ThomasMichon/copilot-extensions/actions/runs/47543277465)
completed with sixteen selected successes, eight failures and eighty-one
unrelated skips. The Windows SDK now admits the source without Python/UV, but
`Start-NativeDaemon` reaches the Python daemon-instance adapter before the
foundation can establish its interpreter. The independent POSIX installer-helper
preparation correction does not supply this missing Windows lifetime contract.

**Agent-recommended receiving design:**

1. Keep admission in its current owner: the fixed installation caller validates
   source and publication authority before any acquisition. The shared process
   library owns instance/lifetime records, not another installation-policy parser.
   Default callers continue to require their prepared Python.
2. Add an opt-in finite native-bootstrap instance path in the existing shared
   owner. It must reserve before independent creation, bind the original retained
   native process identity and admit before bootstrap work. It uses the canonical
   inventory and transitions, not a second registry, PID file, election or
   unleased launch. Only the addressed finite foundation/first-use phase adopts it.
3. Keep the existing native creation/Job/caller-custody and bounded-child owners.
   A native cold guard must enforce its finite operation bound and the applicable
   runner-renewed test lease independently of the original caller. Stopping a root
   is not descendant settlement: bounded children retain their existing private
   containment, and independently accepted children retain their own instances.
   Preserve monotonic observation of the hard bound, unattended defaults, the
   explicit interactive exception and unknown-outcome holds. The finite bootstrap
   operation deadline is not a production daemon expiry. Keep record locks short:
   no source-tree walk, acquisition, subprocess or network wait under mutation
   custody.
4. Once the foundation's validated interpreter is available, authenticate a
   transition of the same process and instance into the existing prepared Python
   guard before ordinary request/installer or general-purpose daemon work.
   Confirm prepared receiver support from its actual runtime before handoff;
   never infer support from package versions. Do not reset the original hard
   bound, mint a replacement instance or report completion from acknowledgement.
5. Introduce no first-party native source/custom binary, helper compilation,
   emitted interop, test-interpreter injection or per-request helper service.
   Use stock PowerShell/platform facilities for the native adapter. Equivalent
   native process and filesystem identity, private inventory ownership, bounded
   snapshots and safe atomic replacement are mandatory. A new native identity
   representation requires explicit paired receiver/cleanup support and native
   parity evidence; unavailable or unsupported capabilities refuse before
   reservation instead of falling back to timestamps, paths or PID-only checks.
6. Publish receiver support before caller adoption. Keep normal prepared Python
   semantics and independently updated consumers compatible. Regenerate declared
   source/archive/vendoring inputs and changefiles through their existing owners.
   This bounded compatibility work does not declare the remaining compiled
   legacy callers compiler-free or complete CF8403-P1/P2.

This targets a bounded portion of
[attributed daemon custody](../../../visions/plugin-services/README.md#attributed-daemon-instances)
and [boot from zero](../../../visions/installer/README.md#boot-from-zero), while
preserving
[authoritative runtime replacement](../../../visions/installer/README.md#authoritative-runtime-replacement):
incoming readiness/current selection, user state and protected runtime generations
remain independent from outgoing retirement and delayed cleanup. No new
coordinator, maintenance enrollment or rollout is proposed.

### Cold receiving controls

- Import/capability probes with Python and UV absent must perform no acquisition
  or registration; unsupported/partial receivers refuse before independent
  creation. The new adapter itself must not compile or emit helper code.
- Native/Python protocol controls must cover reservation, authenticated bind and
  admission, positive refused-creation cancellation, normal finish, corrupt or
  foreign records, source/runtime replacement, concurrent mutation and unknown
  failed-launch preservation. Any identity extension must retain equivalent
  kernel volume/file identity, owner and indirection checks.
- Actual isolated Windows controls must close every fixture-owned caller Job and
  retain the original native process/descendant identities. Verify caller-loss
  survival, finite failure/expiry settlement and protected/unrelated preservation;
  a live process before caller cleanup is insufficient.
- Prepared handoff controls must retain one instance/process and its hard bound,
  reject an incompatible receiver before ordinary work, and preserve failed or
  interrupted preparation without a fabricated ordinary receipt.
- Run existing prepared-backend regressions and affected archive/install
  contracts. Keep effectful native coverage outside required unit-only CI and
  reuse the existing admitted native owner; do not add a competing fixture family
  or convert unavailable/platform skips into acceptance.
- Measure cold/warm admission and lease-monitor work. Cache platform capability
  discovery per process, observe the scoped record rather than scanning the
  inventory, and back off bounded read failures without extending the hard bound.
  Preserve the original caller-acknowledgement and operation/cleanup limits.
- After current-source review and required CI, complete all original 24 selected
  Windows/Linux cells with their original bounds and assertions. Merge the actual
  consumer contribution only after that evidence passes. This does not qualify
  the parent's later foreground/service migration, containing release or rollout.

## Journal

This index links the current inline proposal and the dated sidecars retaining
original entries and qualification details, newest first:

- 2026-12-06 - #9026 merged as `9105feb228a4a2a2ecdd8c9e9fdb87ce823ad36e`.
  [All 24 original native cells](https://github.com/ThomasMichon/copilot-extensions/actions/runs/47658183933)
  passed at final source `9087015be91e0fe9998f8c8e79b83ddf0c13d979`, after
  [required strict/unit CI](https://github.com/ThomasMichon/copilot-extensions/actions/runs/47658042203)
  and current-head review with no open findings. The Windows original case
  closes its caller Job before the durable receipt and installed consumers
  complete; its ten-case native packet passed in 124.82 seconds. All original
  bounds and cleanup assertions remain. This closes NCB2/NCB3/NCB-V only;
  CF8403-P1/P2/G, the global gates and parent P4bD/P4bP/V8 remain with their
  existing owners. No containing release, installed update or rollout is claimed.
- 2026-12-06 - the next native portfolio completed 23/24 cells. The remaining
  original Windows packet correctly refused its default scratch sandbox under
  the old runner-temp-only native venue check. That same hosted test owner now
  recognizes its canonical default Windows sandbox without accepting arbitrary
  configured roots, local/self-hosted venues or nested containment. Forty focused
  admission/lifecycle/prepared-source controls pass after retaining the canonical
  scratch helper's complete source closure; full qualification and merge remain.
- 2026-12-06 - the current native portfolio completed 22/24 cells, including all
  twelve Linux cells. The Windows caller-loss packet now uses its native test
  owner's ordinary OS-temp selection rather than a Network Service-owned drive;
  the supervisor-failure consumer check retains its deliberately failed receipt.
  The Bridge bootstrap guard follows the canonical seasoned UV pin. Qualification,
  current-head review and merge remain open; no ownership policy or bound changed.
- 2026-12-06 - #9026 adds the explicit cold native launch and fixed Dispatch
  first-use/foundation adoption after the merged provider expansion. Separate
  instances retain original finite bounds and hand off before ordinary work.
  Six actual native factory controls, 18 foundation-closure controls and 26
  focused Dispatch admission/prerequisite/lifetime controls pass. The original
  production-lifetime packet correctly refuses outside its disposable hosted
  CI owner; its full 24-cell qualification, consumer review and actual merge
  remain required. NCB2/NCB3/NCB-V and all broader gates remain open.
- 2026-12-06 - finite native receiving and focused controls merged in #15500.
  The affected Windows packet passed 175 cases, Linux passed 171, and all
  11,594 admitted units passed with coverage inside the unchanged 300-second
  bound. This closes NCB1 only. Next is NCB2's fixed first-use/foundation
  integration, then the original 24-cell portfolio; NCB3, NCB-V and the broader
  compiler-free and parent lifetime gates remain open. No rollout is recorded.
- [2026-12-05 - bounded cold foundation scope and receiving proposal](#native-cold-foundation-receiving-proposal)
  (proposal only; no source or native qualification credit).
- [2026-11-14 - complete compiler-free tracking intake](../backlog-reconciliation/journal/2026/11.14-compiler-free-and-source-qualification.md)
- [2026-11-02 - private inventory creation ownership](journal/2026/11.02%20private-inventory-ownership.md)
- [2026-11-01 - merged finite source and non-UI safety preparation](../lean-runtime-dependencies/journal/2026/11.01%20non-ui-process-safety.md)
- [2026-10-30 - compiler-free finite process custody](../lean-runtime-dependencies/journal/2026/10.30%20finite-owned-process.md)
- [2026-10-30 - compiler-free PowerShell instance custody](../lean-runtime-dependencies/journal/2026/10.30%20powershell-instance-custody.md)
- [2026-10-28 - SDK caller bounds and native qualification](../lean-runtime-dependencies/journal/2026/10.28%20sdk-caller-qualification.md)
- [2026-10-26 - compiler-free amendment](journal/2026/10.26%20compiler-free-amendment.md)
- [2026-10-25 - retirement and completion](journal/2026/10.25%20retirement-and-completion.md)
- [2026-10-24 - native and installer qualification](journal/2026/10.24%20native-and-installer-qualification.md)
- [2026-10-23 - design and initial integration](journal/2026/10.23%20design-and-initial-integration.md)
