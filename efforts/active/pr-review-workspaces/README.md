# PR Review Workspaces

- **Slug:** `pr-review-workspaces`
- **Repo:** copilot-extensions
- **Branch(es):** Planning proposal, then separately admitted implementation slices against `dev`
- **Created:** 2026-10-29
- **Status:** Active
- **Vision:** `visions/plugins/agent-pull-requests/README.md` and `visions/plugins/agent-worktrees/pull-requests/README.md`
- **Umbrella issue:** #9535
- **Related owners:** #6007 / #7188 (PR service), #7051 (provider conformance)

## Goal

Let one reviewer obtain PR data, analyze exact source, synchronize subsequent
changes, and submit its selected comments and verdict through one PR-domain
toolset. The current source continuation implements the reviewed first-party
test-source version preparation prerequisite for dependency-first observer
acceptance, while
retaining its reviewed negotiated bulk contract and unchanged 60-second
invocation lifetime. Independently review, merge and adopt the
[source-version plan](first-party-source-versioning.md) before policy code;
source acceptance remains separate from release, configuration adoption and
live qualification.

## Guiding Intent

Let one reviewer obtain PR data, analyze exact source, synchronize subsequent
changes, and submit its selected comments and verdict through one PR-domain
toolset. The successor `agent-pull-requests` plugin owns this capability. Its
existing service is the candidate owner of a shared caching database; a client
can materialize a coherent local representation without another agent
assembling and interpreting bespoke review packets.

The planning baseline cleared review in #9537. Source implementation is now
admitted in incremental, reviewed slices under #9535. Installation, updates,
deployment, credential changes and live review effects remain separately gated.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Planning coordinator | Capture intent, reconcile existing owners, publish the planning proposal | This effort and #9535 |
| PR-domain implementer | Own the admitted source-only read-generation slice and its tests | #9535 |
| Reviewer integrator | Future admitted consumer and end-to-end qualification; not assigned by this proposal | Separately claimed source issue |

## Coordination

- **Topology:** A documentation-only proposal followed by independent, reviewed
  source slices against `dev`; implementation admission is separate.
- **Host (owns proposal PR):** Planning coordinator.
- **Delegates:** One PR-domain implementer; no recursive delegation.
- **Existing owners:** Preserve the PR service/watch/registration scope of
  #6007 and #7188, #7051 conformance, credential providers, service lifecycle,
  and Worktrees source/publication/resource authority. Extend their contracts,
  not their campaigns or authorization.
- **Handoff:** Continue from this README and its linked architecture proposal.
  Future participants claim concrete slices before editing overlapping source.
- **Boundary:** No second watcher, credential issuer, review task queue,
  posting ledger, service activation, or fleet rollout is created by this plan.

## Context

The existing PR capability already has versioned native snapshots, full-thread
reads and provider/account resolution. `agent-pull-requests` has a thin
provider-compatible client and an existing watch/service ownership boundary.
These are reuse points, not proof that a complete PR workspace/cache or
review-submission interface already exists.

Relevant current references:

- [PR plugin](../../../plugins/agent-pull-requests/README.md)
- [Native observation](../../../plugins/agent-worktrees/docs/pr-observation.md)
- [Existing service campaign](../durable-pr-watch-delegation/README.md)
- [PR lifecycle conformance](../pr-lifecycle-conformance/README.md)
- [Service contract evolution](../../../docs/patterns/service-contract-evolution.md)

The proposal advances the existing provider-neutral reviewer and first-class
PR-service intent. New guarantees about coherent workspaces, incremental
synchronization and cache/receipt separation should be reconciled into the
existing owning visions before runtime realization. Do not copy implementation
schemas or progress into those visions.

## Request

**Summary of settled operator direction:** one agent should be able to read PR
data, analyze it and post its review through tools. Provide an initial local
representation and subsequent incremental synchronization. An interim ADO
agent may update the feed and post an explicit review, but should not remain a
semantic evidence-translation layer. ADO is the first usable end-to-end slice;
the design remains provider-neutral. Place the capability in the successor
`agent-pull-requests` plugin/toolset and consider its service as the caching
database host. Capture the remaining vision and architecture build-out in this
canonical effort.

The verbatim operator inputs, scope selections and preceding design discussion
are preserved in [inception-transcript.md](inception-transcript.md).

The current adopter direction is CLI-first PR observation; the later
[operator clarification](inception-transcript.md#operator---cli-observation-and-mcp-question)
preserves its wording. The agent-recommended CLI observer contract cleared
review in #10819 and its bounded source implementation is separately admitted.
It does not replace the wider reviewer workflow or confer configuration-adoption
or live-effect authority.

## Scope Approvals

The selected **`bulk-source-only`** / **`REVIEW+ADD`** continuation retains the
60-second CLI lifetime and adds negotiated bulk-read support within the existing
service/client/tests/docs. Source scope approval is not plan acceptance: the
[bulk amendment](cli-observer-adopter-slice.md#negotiated-bulk-read-amendment)
must clear independent review and merge before implementation.
That independent plan gate is satisfied by merged #14578; bulk implementation
and its qualification remain separate open items.
Existing SDK 180/600-second bounds and Gateway body/frame/response, admission
rate/burst and request-deadline limits remain unchanged. Configuration adoption,
credentials/access changes, runtime installation/update/restart, deployment,
live provider effects, desktop experiments and new runtime resources remain
outside this source-only scope.

The source contribution continuation includes ordinary dependency/source fixes,
contained tests and normal isolated source PR delivery. The
[first-party source-version proposal](first-party-source-versioning.md) is
agent-recommended design, not an already implemented compatibility mechanism.
Its independent plan gate precedes metadata/test-policy code; no future
compatible version, operational release or runtime effect is selected by it.
That gate cleared in #14629 before the preparation source continuation.
Preparation source acceptance is separate from the later library API release,
truthful compatible minimum and actual installed-dependency upgrade.

## Plan

The decomposition and technical acceptance below are **agent-recommended**.
The source implementation continuation is admitted; operational effects are not.

### Phase 0 - Capture and review the planning baseline
- [x] Confirm `pr-review-workspaces`, canonical source placement and ADO-first
  scope; capture the request without private deployment context.
- [x] Check existing efforts/issues and retain service/provider/lifecycle owners.
- [x] Record the [architecture proposal](architecture.md), risks and validation
  plan; distinguish desired behavior from existing source capabilities.
- [x] Land the documentation-only proposal through ordinary review and CI (#9537).
  This does not admit runtime implementation or rollout.

### Phase 1 - Reconcile standing intent and architecture
- [x] Reconcile the existing PR plugin/capability visions; revise their
  intent-level features and behaviors where this proposal extends them.
- [x] Specify PR-domain ownership, service-backed cache and client workspace
  roles without retaining a parallel forge implementation.
- [x] Resolve the proposal's explicit architecture decisions and document
  capability discovery, supported peer behavior and expand/migrate/contract.
  Reviewed admission #9787 is the bounded
  [existing-owner service/client integration](service-client-integration-slice.md):
  optional existing-gateway routes, immutable framed materialization and the
  same protected operations; no new transport or deployment owner.
- [x] Admit concrete implementation slices through their own reviewed plans
  and source claims; keep operational rollout separately authorized.
  The first bounded [read-generation slice](read-generation-slice.md) is claimed
  under #9535; its contract amendment cleared review in #9641 before source
  realization. Cache, acquisition, source attachment, submission and bounded
  service/client contracts subsequently cleared their own review gates.

### Phase 2 - Build the ADO read and source path after admission
- [x] Implement the admitted offline read-generation builder and comparison
  entry point with synthetic contract tests; live acquisition remains open below.
- [x] Implement the reviewed protected-owner embedding and shared provider
  collection seam; actual owner adoption and live qualification remain open.
- [ ] Provide initial normalized load and section-aware incremental sync using
  the existing provider and credential authorities.
  Next is the finite [authorized acquisition slice](acquisition-slice.md),
  extending the existing provider reader without another HTTP client.
  Its source is merged in #9667; live qualification requires an actual trusted
  owner. The [owner-executed adapter proposal](owner-read-adapter.md) addresses
  adopters without a qualified typed credential owner, without inventing one.
- [ ] Add coherent cache generations, completeness/freshness, bounded recovery
  and materialized local read views.
  The [immutable generation-cache slice](generation-cache-slice.md) merged in
  #9693, reusing the existing PR storage owner and keeping operation receipts
  separate. Source client metadata materialization is merged in #9795; actual
  service/client adoption and source acquisition remain open.
- [x] Implement source-only normalized native/service client operations,
  immutable framed metadata materialization and explicit selected submission
  through the existing cache/store/provider/resource/lifecycle seams (#9795).
- [x] Implement the reviewed source-only immutable generation cache, scoped CAS,
  retained lookup, explicit bounded recovery and receipt-isolation controls.
- [ ] Attach exact shallow source/head/common-baseline workspaces through the
  existing source owner; retain previous review generations and refs.
  The [exact local source-attachment slice](source-attachment-slice.md) starts
  with already prepared objects through the existing workspace/resource owner;
  it does not invent a fetcher or silently adopt a read-only reference checkout.
- [x] Implement the admitted exact local source inspector, native mapping/blob
  verification, immutable ref retention and separate generation-bound attachment
  envelope (#9708); fetching, owner adoption and live qualification stay open.
- [x] Complete source acceptance of prepared-only async execution/drain, actual
  request-native custody and immutable inspection admission (#9928). Acquisition,
  actual tool-host adoption and live qualification are separate open gates.
- [ ] Preserve existing GitHub behavior and use a provider-neutral contract.

### Phase 3 - Build explicit submission and reconciliation after admission
The [explicit submission/reconciliation slice](submission-slice.md) selects an
extension of the existing `ReplayStore` envelope, not a second posting ledger.
- [x] Review and admit the source contract (#9724); no serving/backend adoption
  or effect authority is inferred from this admission.
- [x] Realize the existing-store data portion: explicit v2 adoption, selected
  immutable intents, reserved growth, ordered fences and native receipt
  preservation (#9731). Source executor realization is recorded below.
- [x] Accept selected comments, owned-thread updates and a named verdict bound
  to the reviewed candidate; preserve caller/repository authority boundaries.
  Source library and synthetic protected-owner validation merged in #9745;
  actual installed owner/adopter qualification remains in Phase 4.
- [x] Perform fresh required checks and readback inside the operation, without
  coupling review authorization to unrelated merge-readiness requirements.
- [x] Preserve completion settings and other reviewers' state; represent
  confirmed, unattempted and unknown partial outcomes without blind replay.
- [x] Keep durable submission intent/receipts separate from rebuildable cache
  data, even if they share an owning service or physical database.

### Phase 4 - Integrate and qualify the reviewer after admission

- [ ] Review, merge and adopt the [first-party source-version and dependency-first
  acceptance plan](first-party-source-versioning.md), then qualify its source
  preparation, actual dependency upgrade and existing observer return path.

The [existing-owner tool surface](tool-surface-slice.md) is source-accepted in
#9845/#9928; actual adoption remains open. The reviewed source-only
[CLI observer adopter](cli-observer-adopter-slice.md) composes the existing
read-only service host without another backend or an MCP prerequisite.
Exact-source acquisition remains explicitly unavailable, not a broad fetch fallback.
The [negotiated bulk-read amendment](cli-observer-adopter-slice.md#negotiated-bulk-read-amendment)
cleared independent review in #14578 before the source continuation. Its
contained implementation qualification is recorded in that slice; exact-head
source review, CI and publication remain separate gates.
- [ ] Let the reviewer own load/sync, local analysis and explicit submission
  without an ADO interpretation intermediary.
- [ ] Preserve caller-owned rubric, consent and required independent finding
  checks; cache contents or a review-plan file are not authority grants.
- [ ] Prove one eligible ADO review end-to-end, then qualify concurrent
  independent reviewers and unchanged-head follow-up.
- [ ] Record release and separately authorized installed/serving qualification;
  resolve or transfer every remaining acceptance item before completion.

## Validation Plan

- [x] Planning capture matches the operator inputs; all additions remain
  visibly agent-recommended and public artifacts contain no private context.
- [ ] Initial load, no-change sync, author reply/edit/deletion, new source head
  and target-only movement preserve honest revision and completeness evidence.
- [ ] Pagination omissions, partial reads and unsupported deltas never appear
  as empty-success evidence; explicit bounded section refresh is supported.
- [ ] Cache scope separates provider, endpoint, repository and account/principal;
  credentials are renewed per request/page through their existing owner.
- [ ] Interrupted/concurrent sync cannot publish a half-written current
  generation or hide a newly observed head behind old source.
- [ ] Exact source/head/base/path/blob mapping, renames, deletions and binary
  coverage remain explicit, with no merge, build or dependency restore.
- [ ] Changed-head submission refuses or reports the provider's actual race
  limitation; no atomic multi-action guarantee is fabricated.
- [ ] Lost responses and partial review batches preserve platform IDs and
  unknown outcomes; retry does not duplicate confirmed comments or votes.
- [ ] Cache rebuild/eviction cannot erase pending/unknown submission receipts,
  revive canceled work, or create posting authority.
- [ ] Native and service clients use compatible semantics, explicit capability
  discovery and honest unavailable-backend behavior without silent fallback.
- [ ] One real eligible ADO review covers load, sync, source analysis, required
  independent finding check, submission and verified readback; stage timings
  are generated by operations rather than reconstructed later.
- [ ] Existing observation/subscription, provider, publication and service
  lifecycle consumers retain their own conformance and rollout gates.

## Proposal

[Architecture proposal](architecture.md) records the current working design,
including service-backed caching, local materialization, source attachment,
submission recovery and remaining decisions. It is not a shipped CLI or wire
contract.

## Journal

### 2026-11-26 - Qualify source preparation without waiving publication gates

- Source CI `45763146705` and required PR CI `45763545089` passed after preserving
  older lifecycle owners' optional-deadline compatibility and every original
  positive control. Further review corrections bound ordinary sandbox retries,
  forward the Darwin census deadline and preserve the original preparation
  isolation/configuration assertions; 119 focused controls and strict typing
  pass. Actual macOS qualification of the new census path remains separate.
- A read-only native-owner API control identified a sequencing boundary:
  Worktrees scratch settlement/removal and Procutil recursive clear reject a
  deadline argument, while the provider has a separate ten-second root-lock
  wait. The [unaccepted source prerequisite](first-party-source-versioning.md#proposed-native-scratch-deadline-prerequisite--not-yet-accepted)
  records existing-owner extension versus an explicit compatibility/refusal
  decision. No API effect body, new owner, runtime change or larger budget was
  used. Preparation acceptance remains open rather than claiming all modes
  meet a contract their current owner cannot receive.
- Candidate `f021295f18` passed exact-input unit coverage and all source guards
  in `45755627325`, and the existing Linux/macOS native acceptance workflow
  `45755646426`, including its manual Linux source-consumer packet. The full
  dependency-age audit now accepts the canonical application associations.
- Extra-marker folding preserves target predicates and actual resolver bounds.
  Further source fixes distinguish confirmed constructor/readiness refusal from
  uncertain allocation, retaining the latter's pending owner; the disconnected
  container pass uses the same conditional tooling entrypoint as preparation.
  Focused retry, uncertainty and installed-tooling/empty-cache controls pass.
- Follow-up absolute-deadline controls carry startup, execution and native
  settlement within one preparation budget, preserving ordinary caller clocks.
  Six actual Windows controls pass: delayed startup, file-holding descendant
  timeout, ordinary descendant exit/timeout, cancellation and temp-cap refusal.
  Linux/macOS qualification and deterministic provenance work counts remain
  separate from installed, desktop or representative tail-latency proof.
- Source publication remains open: fresh independent assessment, all exact-head
  required checks, resolved blocking threads and provider-confirmed mergeability
  are required. The provider has reported a conflict while immutable Git
  ancestry proves the advertised target is an ancestor; do not bypass that
  contradiction or repeatedly rewrite unchanged source to hide it.
  The advertised PR base can lag the live Dev ref, so that ancestry observation
  alone is not proof of a provider defect. Subsequent actual Dev advances were
  reconciled with backups and preservation of both positive admission packets.
- The preparation item, dependency API/release/minimum/application-upgrade work
  and existing observer acceptance remain open. No runtime or rollout proof is
  inferred from source qualification.

### 2026-11-26 - Retain preparation review and qualification gates

- The retained same-caller source candidate `ce283b5acd` passed its exact unit
  packet and all 209 Linux consumer controls in run `45742930282`, including
  real UV/PEP517 backend-descendant timeout, original native settlement callback
  custody, and genuine clean-interpreter tooling dispatch. These are source
  qualifications, not a merge, release or installed application upgrade.
- #14650 remains the preparation-only source vehicle; it is not merged and
  #11084's actual dependency-upgrade High is not resolved.
- Addressed pending-owner ordering, native cleanup custody, existing reader
  fixtures, all supported tooling entrypoints and bounded prepare-only reuse.
  Further source assessment identified the relocated Manager tool closure,
  ordinary build-descendant settlement and complete snapshot-index forwarding.
  Their focused corrections preserve the existing owners and budgets.
- The reconciled candidate's exact admitted unit packet passed in the existing
  Linux CI owner. Manual consumer qualification exposed genuine snapshot/test
  contract failures, retained as failures and corrected before another attempt.
  The same run's dependency-age audit separately refused five optional
  first-party application declarations lacking public release metadata.
  No check is waived; current required CI/review and Linux consumer outcomes
  remain source-acceptance gates, separate from API/release/upgrade acceptance.

### 2026-11-25 - Implement the reviewed source preparation prerequisite

- Factored the release-owned Main seed/changefile computation/admitted apply
  seam and reused it for contained source-test metadata. No full promotion,
  source-body rewrite or new allocation/cache owner is involved.
- Existing source-test composition retains numeric bounds for both canonical
  and materialized sources, binds pinned source/Main/changefile/tool/build
  inputs, preserves the aggregate deadline, and publishes readiness only after
  the existing preparation scope's cleanup. Unsettled preparation retains the
  original owner and failure evidence.
- Real offline UV controls cover raw frozen-source rejection, owner-allocated
  resolution and above-candidate refusal independently of the requested floor.
  Source/cache, promotion parity, markers, input invalidation and cleanup
  controls pass locally; exact-head source CI/review/publication remain gates.
- No Procutil/Core API extraction, compatible release floor or actual
  application-only dependency upgrade is claimed. Existing #11084 and its
  dependency High remain open; the broader effort stays Active.

### 2026-11-25 - Propose first-party source-version composition before code

- The real source-test owner retains release minima even with canonical local
  overrides; a contained frozen-source diagnostic rejected the incompatible
  numeric minimum. This is not an installed-upgrade or compatible-API result.
- Proposed release-owned candidate metadata preparation and dependency-first
  qualification in [the source-version subplan](first-party-source-versioning.md).
  Policy code, a compatible released floor and the actual application-only
  upgrade remain unimplemented; independent plan acceptance comes first.
- Existing #11084, its dependency finding and the wider source/adopter gates
  remain open. No runtime, manual release or operational effect is included.

### 2026-11-25 - Refresh source acceptance independently of release sequencing

- Rebased the existing observer candidate onto current `dev`, preserving the
  original source and recovery refs. The sole conflict was concurrent positive
  unit admission: all upstream and observer nodes, source bindings and coverage
  targets are retained. Repeated source groups were coalesced within the existing
  compact representation to stay below the unchanged file-size cap; no test,
  coverage or execution budget was reduced.
- The compatible Procutil dependency floor and actual older-dependency upgrade
  regression remain open. A passing review that still lists that High finding
  is not its resolution. This source refresh neither selects a future version
  nor admits a library release or an alternative package contract.
- Contained bulk qualification remains recorded below; current-head checks,
  independent review and merge acceptance must be refreshed after this rebase.
  Release, installed dependency qualification and operational adoption remain
  separate open gates; the parent effort stays Active.

### 2026-11-25 - Hold source acceptance on the compatible dependency floor

- Current-head review identifies an unresolved application-upgrade requirement:
  the preceding installed Procutil lacks borrowed stdio, but application
  metadata still allows retaining it. The compatible dependency/release floor
  must be established before source acceptance; the finding remains open.
- Current Main declares Procutil `0.1.57-dev1` without the new borrowed-stream
  API, while the development manifest remains `0.1.0-dev7`. Promotion owns
  version allocation from the last shipped Main; the development-only bump
  preview is not a truthful released-API floor. No library version was guessed
  or manually stamped, and no dependency constraint was weakened.
- Compact exports now include optional typing/output helpers only when present
  in the selected installed layout. Nine focused old/new-layout and relocated
  export controls pass, retaining the new layout's typing closure and unique
  archive members.
- A source release/dependency-floor continuation remains with the owning
  maintainer objective. This is not a new human-only review requirement or a
  request to reapprove the already-approved bulk source scope. Runtime,
  configuration adoption and live-provider effects remain excluded.

### 2026-11-25 - Preserve public exchange and Python frontdoor compatibility

- Corrected review findings so refreshing discovery never changes public
  `exchange("chunk", ...)` results; only the materializer opts into grouped
  replies. Unsupported optional contracts retain all diagnostic entries.
- Dedicated process entry selects raw handles, while importable Python
  frontdoors preserve procutil's refusal of buffered/text wrappers. Actual
  partially consumed input and pending-output regressions pass without
  unbounded reads or flushes outside the finite owner.
- The refreshed source passes 21 real HTTP controls, all 40 observer controls,
  the fresh-wheel console control and 14 actor-free units. Maximum stored
  16-MiB materialization completes within the unchanged lifetime in 35.437
  seconds. Exact-head independent review, required CI and remaining applicable
  native-check disposition are still publication gates; no CI is bypassed.

### 2026-11-25 - Qualify the negotiated bulk source continuation

- Implemented opt-in bounded representations on the existing authenticated
  capability/chunk operations, leaving default strict discovery, operation
  lists, single-frame replies and the current cache/retention owners intact.
- Nineteen real fresh-challenge HTTP/WebSocket controls pass, including the
  maximum stored 16-MiB generation within the unchanged 60-second CLI lifetime,
  the 4-MiB pacing regression, escaping, legacy wire compatibility, rollback,
  corruption, interruption and retirement between members.
- Twelve actor-free codec controls, 38 existing observer controls and the
  fresh first-party wheel case pass. New-code whole-file strict checks pass
  for Linux and Windows; required exact-head CI and source review remain open.
  Release, adoption, live-provider qualification and the broader effort remain
  outside this finite source result.
- Refreshed compact-export validation exposed an optional process-output helper
  regression in the touched bundler. Restored both supported layouts without
  duplicate members while retaining the required native typing module; four
  focused controls and the changed files' Linux/Windows strict checks pass.

### 2026-11-25 - Adopt the independently reviewed bulk source contract

- #14578 merged as `5ed58a02a26b8b545fb39f0652d8787b1854dece` after exact-head
  Copilot approval `6060722124` and required green CI.
- The source continuation adopts that reviewed plan and its strict legacy
  discovery, bounded transport and real-consumer validation obligations.
  Bulk implementation and validation remain open; the broader effort stays Active.

### 2026-11-25 - Reconcile the finite observer with current source

- Preserved the pending buffered-stream refusal and compact-export correction
  before rebasing the owned candidate onto current `dev`. Upstream process
  cleanup, suspended-observer admission and native lifetime changes remain.
- Eleven focused non-desktop stdio controls, 39 observer/fresh-wheel controls
  and three compact-export controls pass through the contained source runner.
  The 13 changed Python files pass the whole-file strict ratchet for both
  Linux and Windows. No desktop or live-provider qualification was performed.
- Regenerated lifecycle archives, native source snapshot plans and current
  footprint producers through their canonical owners. Refreshed unit-source
  bindings retain the current upstream positive test selection and budgets.
- Captured the source-only negotiated bulk amendment and its unchanged limits.
  Its required plan review is pending; bulk implementation and the existing
  large-generation finding remain open. No source merge, release, adoption,
  runtime update or parent-effort completion is claimed.

### 2026-11-17 - Refresh observer source and isolate worker imports

- Refreshed the source candidate against current `dev`, preserving upstream
  contracts and regenerating lifecycle archives and producer metadata from
  their canonical owners rather than selecting a conflicted binary.
- The optional observer worker now uses isolated Python mode in its selected
  application interpreter. The installed-wheel control covers both a
  checkout-controlled package and `PYTHONPATH` shadowing without source finders.
- The 36 observer controls, one fresh installed-wheel control and 13 selected
  borrowed-stream/logfile controls pass within their existing bounds. Native
  ConPTY success and blocked-input timeout are automated consumer evidence;
  desktop/window/focus observation was not performed or inferred.
- Current required CI and renewed review remain separate source gates.
  Configuration adoption, SDK qualification, live observation and rollout
  remain open with their existing owners; the parent is not complete.

### 2026-11-06 - Qualify the bounded CLI observer source candidate
- The optional read-only profile reader, existing authenticated client/facade
  composition and one-shot CLI path are implemented without a profile writer,
  backend adoption, new service or source-fetch lane.
- Request input and JSON response delivery stay inside the canonical finite
  process owner using borrowed streams. One 60-second observer deadline covers
  all IO; original physical-cleanup failures and retry custody remain visible.
- The [CLI slice](cli-observer-adopter-slice.md#local-source-qualification)
  records 30 current unit controls, six native synthetic Gateway/read-owner
  scenarios and fresh first-party wheel/console qualification across focused
  packets. Existing unbound/embedding controls and borrowed-stream consumers
  pass. Actual first-use third-party acquisition and host installation are not
  qualified by the reused prepared external dependencies.
- Enforced Linux/Windows typing, dependency-age, install-contract,
  documentation and touched Python lint checks pass. Generated lifecycle
  archives are refreshed from canonical source with changefiles for their
  affected consumers; this is source, not a runtime update.
- Exact-head review, required CI, managed publication and actual release remain
  pending. The parent remains Active with eight Plan and eleven Validation
  gates open; no profile adoption, provider access, reviewer effects, serving
  changes or rollout is admitted by these local results.

### 2026-11-06 - Admit the reviewed CLI observer source implementation
- #10819 merged as `ce18a228c5f143a07efcc2d96b36bca9c6f25fc2` after assessed
  review, required green checks and resolution of its documentation-impact thread.
- The operator separately admitted the bounded CLI observer implementation,
  tests and normal source publication/release under #9535. The Planning
  coordinator continues as the PR-domain implementer for this source slice.
- Preserve the existing native host, credential, cache/journal and lifecycle
  owners. Configuration adoption, installation/runtime updates, serving changes,
  live provider/review effects and rollout remain excluded.
- The implementation reuses the canonical finite process owner, adding only
  inherited request-input handoff where needed to bound a blocked CLI read.
  The parent eight Plan and eleven Validation gates remain open.

### 2026-11-05 - Plan the CLI-first observer adopter
- The operator clarified CLI tools as the intended PR-observation interface;
  the full wording is retained in the inception record. MCP was discussed as
  an optional adapter, not selected for this continuation.
- Planning advances to Phase 4 under the Planning coordinator. The read-only
  native workspace host from #10609/#10631 stays with its #6007 owner.
- The proposed client slice adds explicit read-only CLI binding without
  another service, credential issuer, cache, PR-policy store or source owner.
  It preserves one-shot async-source refusal and all eight Plan/eleven
  Validation gates. Implementation and operational adoption are not admitted.

### 2026-11-05 - Accept the prepared-source asynchronous SDK
- #9928 merged as `4e0f62e810bd0a91971f3dbd58903f002447a5c9` after
  current-head Copilot approval and all required checks passed. This closes
  only the prepared-source acceptance item, not the parent campaign.
- Review corrections preserve actual native completion and retryable cleanup
  custody, immutable input admission, static getter refusal, discovery-lock
  revalidation and stock bound-request compatibility. The final correction
  pins the original credential reader rather than its replaceable class
  attribute; an override remains available for ordinary metadata but cannot
  advertise owned source preparation.
- The class-reader regression reproduced misqualification before the fix.
  All 40 native request-custody cases then passed with no skips: 143.38 seconds
  of tests and 207.62 seconds including preparation and cleanup, with the
  existing 180/600 bounds unchanged. This packet overlaps earlier evidence;
  its count is not additive to preceding compatibility packets.
- Three newly required toolkit copies were synchronized from their canonical
  sources. Empty and binary stdin passed two actual packaged caller-owned
  process-boundary controls; generator, install and source-binding checks
  passed. No installed/runtime or human-concurrency acceptance is inferred.
- The old admission-alias mismatch in #10335 was already corrected by #10334;
  current source bindings and unit CI confirm that correction.
- Eight Plan items and eleven Validation items remain open. Release,
  actual tool-host/adopter integration, live ADO qualification, concurrent
  reviewers and separately authorized serving/rollout remain future gates.

### 2026-11-05 - Revalidate source preparation after discovery-lock waits
- A preparation binding can change while a source caller waits for shared
  capability discovery. The caller now rechecks its actual source binding
  after acquiring the lock and before selecting a capability callback or
  returning cached discovery data.
- Two focused replacements, of capabilities and exchange, reproduced missing
  refusal before the fix. Both refuse before the replacement runs in source
  scope while remaining available for explicit ordinary metadata calls.
- The complete affected native-custody/checkpoint packet passes 39 cases with
  no skips: 102.36 seconds of tests and 146.30 seconds including preparation and
  cleanup. Source/index and persistent user-PATH observations were unchanged;
  the 180/600 bounds were not increased.
- The current-head admitted Python type-contract CI step, fresh review and
  required CI remain acceptance gates. Interrupted native typing runs for
  superseded candidates are not passing evidence. All nine open Plan items and
  eleven Validation items remain open, without installed/serving qualification
  or rollout authority.

### 2026-11-05 - Qualify service request bindings without invoking getters
- A request property returning the stock bound method could execute before a
  source operation was reserved, leaving its work outside native custody.
  Source qualification now inspects the binding statically in the workspace
  client, initial caller binding and captured native request wrapper. The
  selected stock function is bound directly rather than through a getter.
- Four focused regressions reproduced unsafe construction, qualification and
  native-entry behavior, including a non-property descriptor. They also retain
  explicit metadata getter behavior and late stock bound-method copies.
- The complete affected native-custody/checkpoint packet passes 37 cases with
  no skips: 131.65 seconds of tests and 203.30 seconds including preparation and
  cleanup. The 180-second subsuite and 600-second aggregate bounds are unchanged.
  Source/index and persistent user-PATH observations were unchanged during both
  the failing regression run and the passing packet.
- Source admission still verifies 590 sources without a hash refresh. The
  interrupted typing run for the superseded candidate is not qualification;
  final typing, fresh review and required CI remain gates. All nine open Plan
  items and eleven Validation items remain open. No installed owner, serving,
  acquisition or rollout qualification is claimed, and the earlier unexplained
  PATH change remains unresolved.

### 2026-11-05 - Preserve each native cleanup retry operation

Appending sibling errors to a primary OwnedCleanupError's `cleanup_resources`
changed the resource tuple sealed by its existing retry operation. The original
`retry_cleanup()` correctly refused that altered tuple before invoking its
callback. Two registered retryable-error controls reproduce this refusal,
including the case where one original cleanup callback must fail once.

Request settlement now retains additional original errors in the primary's
request-specific `request_native_cleanup_errors` tuple. Each original exception,
native handle, resource tuple and retry operation remains unchanged. The current
custodian explicitly retries the primary and each retained sibling separately;
settling one error never claims that another is settled. A failed original
callback remains observable and retryable while its sibling can recover.
The controls invoke both actual retry callbacks and their settlement callbacks,
verify unchanged original resources and ensure successful recovery is idempotent.
Cleanup precedence over permission denial and cancellation is unchanged.

The focused expected-red packet records two failures at the existing resource
fence in 9.93 seconds, 76.56 seconds including preparation and cleanup. The
complete native-custody and checkpoint modules then pass 33 controls with no
skips: 142.41 seconds of tests, 209.23 seconds including preparation and cleanup.
The original 180-second subsuite and 600-second aggregate bounds are unchanged.
Private receipts retain exact commands, streams, JUnit, source/index bindings,
and bounded user-PATH type/hash/prefix observations before and after each run.
Both runs retain matching source and registry observations with no reported
cleanup uncertainty. No automatic retry or rollback was performed.

This source correction neither changes Procutil's retry fence nor introduces a
generic recovery policy owner. No source hashes or module baselines are refreshed.
The earlier persistent PATH drift remains unattributed and its prior value is
unknown. All nine outstanding Plan items and eleven outstanding Validation
items, independent exact-head review, required CI, source-unit coverage and
installed/live-adopter acceptance remain open. Publication and integration are
separate from this local candidate.

### 2026-11-05 - Descriptor-safe source preparation qualification

Discovery and preparation descriptors can execute getters during dynamic method
qualification. A descriptor returning the original bound stock method could
also pass the old identity check. Actual WorkspaceTools invocation controls
demonstrate both boundaries without deliberately starting hidden work: the
discovery property executes before refusal, and the stock-method-returning
property and non-data descriptor incorrectly remain source-admissible.
All three focused controls fail on the preceding candidate.

Qualification now inspects static bindings without executing custom getters.
The existing stock function identities and genuine bound instance method copies
remain supported; explicit metadata calls still execute their configured
descriptors. The built-in instance dictionary descriptor distinguishes class
methods from unbound function shadows without invoking a custom dictionary
getter. This is bounded discovery/preparation qualification, not arbitrary
Python isolation, a new credential authority or a new execution owner.

The expected-red packet records three failures in 19.13 seconds, 85.50 seconds
including preparation and cleanup. The corrected complete native-only,
native-custody and workspace-tool packet passes 69 controls with no skips:
195.36 seconds of tests, 240.28 seconds including preparation and cleanup.
The 180-second subsuite and 600-second aggregate bounds are unchanged.
Private receipts preserve commands, separate output streams, source hashes and
index trees before and after each run, plus bounded user-PATH type/hash and
test-prefix indicators. Both runs retain identical source and registry
observations and report no cleanup uncertainty; no rollback, guard bypass or
unchanged retry was used in this correction.

The earlier exit-125 drift remains unresolved: its saved evidence does not
distinguish PATH data from registry-type/presence changes or establish the
writer. These new observations do not prove restoration or attribution.
All nine outstanding Plan items and eleven outstanding Validation items remain
open, along with source-unit coverage, independent exact-head review, required
CI and the existing publication, adoption and rollout gates.

### 2026-11-05 - Local native discovery qualification candidate

The prepared-source candidate reconstructs public #9928 head
`be3b6b18ce29054d26e36c521273fe9bb34eafc0` on development base
`e5e13462fbd13f9635b369028686120e64e08bf7`. Three-way integration preserves
later development behavior, including the expanded metadata operations and
bytecode-suppressed process controller. Canonical source archive generation
and the unchanged footprint revision reconcile generated artifacts. The current
unit admission retains every development node, coverage target and budget;
only the two merged Procutil source digests change, and all 588 sources verify.

Native discovery callbacks can hide unregistered offload work. The new async
source lane now refuses a custom callable `ensure_capabilities` before reserving
source work or executing discovery, while ordinary metadata still invokes it.
Regression controls cover coroutine and coroutine-returning wrapper shapes,
zero reservation/callback/offload on refusal, and ordinary metadata completion.
The initial red packet had three expected failures and five passes.

The first corrected combined packet passed 25 native-custody controls and one
native-only control, then failed containment with exit 125 because persistent
user PATH changed during execution. Writer attribution is unknown; no rollback
or guard bypass was performed, and the unexecuted compatibility group was not
credited. An unchanged retry passed all 65 controls across the three complete
native-custody, native-only and workspace-tool modules: 206.60 seconds of tests,
218.05 seconds including preparation and cleanup, with no skips or reported
cleanup uncertainty. The original 180-second subsuite and 600-second aggregate
bounds remain unchanged.

This is a local source candidate, not publication, review acceptance, custody
transfer, installed adoption or rollout. All nine outstanding Plan items and
eleven outstanding Validation items remain open. Fresh source-unit coverage,
current-head review/CI, managed publication and the existing operational gates
remain separate requirements.

### 2026-11-04 - Preserve all native cleanup handles before owner denial

Review 5762468852 confirms the six preceding source findings resolved and finds
one further concrete request-settlement issue: set iteration could report a
permission denial before observing another producer's cleanup failure. Reconcile
all terminal errors first, preserve an original cleanup exception as primary and
retain every additional original cleanup exception through its existing resource
field. Ordinary cooperating callers without a separate source owner must retain
those handles too. The complete native/checkpoint packet passes 25 controls in
65.87 seconds, 105.67 seconds including preparation and cleanup, under unchanged
180/600 bounds. Current source review and CI remain acceptance gates; no original
operational item is closed by this change.

### 2026-11-04 - Correctly scoped review retains six source gates

Normal reconciliation refreshed #9928 to its actual current-`dev` diff.
Review 5762243538 now identifies six tightly coupled source findings rather
than the unrelated inherited paths: custom read-admission producers, overridden
client preparation methods, suspended rejected coroutines, reentrant native
completion, blocked source DNS cancellation and source-owner denial during
credential reading. These findings block acceptance despite green earlier CI.

The source correction retains stock method identities and excludes custom
admission callbacks from only the new source lane, preserving ordinary metadata.
Suspended rejected coroutines keep unconfirmed custody without driving cleanup;
native reconciliation uses idempotent removal. Native credential settlement
preserves source permission denial. New actual-consumer controls exercise these
boundaries, including a blocked resolver under the existing source executor.
Focused suspended/reentrant controls pass three cases. The first native packet
passed ten controls and failed its synthetic DNS hostname assumption; that
fixture is corrected, not credited as passing evidence. Complete current-source
owner/custody validation now passes 68 cases and the native qualification,
DNS and credential-denial packet passes 24, including denial before native
submission. Compatibility observation fixtures now instrument the existing
operations owner instead of replacing the preparation methods being qualified.
The complete compatibility run passed 69 controls and failed its remaining
outdated observation fixture; both corrected busy/withdrawal controls then pass
in the focused rerun. An earlier packet timeout remains failed evidence.
All runs retain the original 180/600 bounds. Fresh exact-head review/CI and
managed merge remain required. No operational
adoption, acquisition, installation or rollout is admitted by these corrections.

### 2026-11-04 - Fresh prepared-source acceptance continuation

A fresh ordinary reservation under #9535 continues the same PR #9928 and
PR-domain implementation slice after the prior reservation's release. The
preserved corrections were reconciled with current `dev`, retaining their
original history. The only merge conflict concerned generated uninstall
producer hashes; the existing source generator refreshed those hashes without
changing the current footprint contract or revision.

The focused contained owner/header/cancellation packet passes nine cases, and
the request-override, older-caller, early-manifest and optional-Fleet packet
passes seven. The first owner packet failed one assertion left over from the
old mutable-input test: successful immutable inspection correctly retains refs.
The regression now verifies both refs resolve to the original admitted range.
This correction was rerun, not credited from the earlier published candidate.
Both packets retain the original 180-second subsuite and 600-second aggregate
bounds. Touched F/E9 lint, fourteen source-module ceilings, generated mirrors,
whitespace and the thirteen-plugin install contract pass.

Complete affected-module validation now passes 65 owner/result-custody cases,
15 request-native/checkpoint cases and 70 native/client tool compatibility
cases. The first complete owner packet failed a readiness check that waited for
an obsolete pending-work count; it now waits for actual client callback entry.
The complete packet was rerun without increasing any timer. Preparation and
cleanup are included in the recorded aggregate durations, not test counts.

Fresh current-head review, required CI, managed merge and actual release
observation remain pending. These are source
acceptance steps only: acquisition, actual host adoption, live ADO review,
concurrency, serving and separately authorized rollout remain open. No original
Plan or Validation item is marked complete by this continuation.

The next review, 5762139762, acknowledges all seven original findings resolved.
Its seven new findings reference unrelated changes included by the provider's
older PR base snapshot, not by the actual current-`dev` comparison. At inspection,
the PR reported base `9d5a27f0062b` and 489 changed files, while `dev` was
`dcb8603d01a6`; the provider's explicit comparison against that current tip
contained 50 files and none of the newly reviewed runtime paths. The original
added shared-process changefile already names both plugins reported missing.
Reconcile the newer `dev` normally without rewriting published history, then
recheck the provider snapshot before treating any verdict as source acceptance.
Do not absorb unrelated runtime repairs into this prepared-source slice.

### 2026-11-03 - Qualified new async source subset implemented

Released main retains native/synchronous raw-dictionary inspection and loop
metadata; the owned-async source lane is new in #9928. Its qualification now
selects actual stock metadata preparation and the existing ServiceCaller
credential producer, not method presence, version markers or arbitrary
callbacks. Unknown new source bindings refuse before resource work admission;
their ordinary metadata/callback APIs remain compatible.

The existing verified-generation read cache retains canonical immutable bytes.
Async inspection receives those bytes, validates the requested generation and
selected scope in the worker, and only then invokes the prepared source owner.
The unsafe mutable-list sealing path is removed. No new quota, issuer, executor
or acquisition path is introduced. Initial actual consumers pass: seven
immutable-input/native compatibility/cleanup cases and two real TLS source
qualification cases, including opaque-callback refusal with ordinary metadata
preserved and a qualified credential/cache/source-read round trip.
Review, remaining source validation, current install-contract and required CI
still gate source acceptance. Acquisition and every Phase4 operational gate
remain open; the effort is Active.

### 2026-11-03 - Exact-head review holds native binding and raw snapshot admission

The current independent review of #9928 found additional actual boundaries.
Four custody corrections are implemented: started coroutines are retained
without closing/driving their cleanup, nested traversal retains the visited
objects, completed-future cycles are classified without callback recursion,
and active waiters claim returned native results before those results are
reclaimed. All 30 contained source-owner consumers pass under the unchanged
180/600 limits. No caller/API narrowing or acquisition was introduced.

Two admission decisions remain open, not satisfied by green CI. The presence
of ServiceCaller's request-native context does not bind an arbitrary configured
credential callback to actual registered native producers. Also, yielding
while traversing an original mutable inspection request lets an unvisited
record change before hashing. There is no existing caller-input mutation fence.
The source selection needs actual immutable-owner snapshot custody or an
explicitly admitted atomic-copy bound/latency; a guessed metadata quota,
unbounded on-loop copy, marker or silently removed raw caller is not a fix.
The PR remains draft pending resolution of those exact owner boundaries.
Source acceptance, acquisition and every operational validation gate stay open.

### 2026-11-03 - Review follow-through preserves prepared-source callers

The existing source owners now retain completed native results for active
waiters, close never-started withdrawn coroutines idempotently and require the
actual terminal drain fence before reporting drained. Returned coroutines check
the original deadline when execution starts. Older ServiceCaller peers retain
metadata but do not claim native-completion support for owned async source.
The clean-room source owner's closed-world package list includes the internal
native-request module.

Inspection identity is streamed in resumable quanta under the same admission
deadline, before native queueing. It does not reinterpret Git output/path limits
as native metadata bytes or record counts. Full validation/copies stay off-loop;
there is no new issuer, capacity setting, executor or acquisition API.
Current contained proof: 25 source-custody controls and eight native/TLS,
mixed-version and loop/delegate consumers passed. The existing actual-Git
package-completeness check passed. Bounds remain 180 seconds per suite and
600 aggregate; prior failed assertions and preparation/control timeouts remain
failures, not passing proof. Current source review/required CI/merge and the
original operational validation plan still gate acceptance.

### 2026-11-03 - Backward-compatible existing-owner implementation selected
- Selected the internal existing-owner extension, not removal of supported
  loop-source or raw-inspection callers. ServiceCaller requests now register
  actual native futures and join their terminal settlement on cancellation.
  WorkspaceClient supplies the current source admission; the existing
  credential-reference reader uses that already owned executor in source scope.
- Active nested client results are tracked before parent settlement; withdrawn
  producers remain retained. Raw inspection change evidence is sealed before
  queueing with existing path/output bounds and compared in the worker.
  There is no acquisition, new executor/service/issuer or quota configuration.
- The first focused actual consumers pass three handoff/sealing cases and three
  real TLS caller/native-registration cases on Python 3.10.20. Required
  compatibility, current installation-contract and current-head review/CI/
  merge follow-through remain in progress; original operational gates stay open.

### 2026-11-03 - Existing-owner client custody boundary requires resolution
- The exact-head review of `eb3f6742c3` adds five genuine source findings.
  Independent terminal-late native registration and retry-bridge retention are
  corrected; sixteen contained owner/result-custody cases pass.
- The remaining client-native boundary cannot be inferred from a cancelled
  asyncio task. The existing `ServiceCaller` offers only construction and finite
  `request`, with no operation-native completion/join interface. A new claimed
  capability flag would not provide actual producer custody. Keep this overlap
  held pending a scoped existing-owner binding decision rather than inventing
  another lifecycle owner or weakening terminal drain.
- Complete inspection change evidence also needs an immutable admission
  boundary, without moving unbounded copying/validation back onto the loop.
  Active nested-result handoff remains part of the pending correction.
- #9928 is held as draft, not merged. Continue with an admitted existing-owner
  native-join/registration and immutable-selection seam, or explicitly narrow
  unsupported loop-client/raw-inspection bindings before publication.
  Acquisition/capacity and every operational acceptance item remain open.

### 2026-11-03 - Nested cleanup observation and internal cache checkpoints
- The next four source findings are addressed by forwarding native lookup/chunk
  checkpoints into the existing operations/cache checks, observing nested
  unconfirmed producers with identity-cycle protection, and directly reconciling
  completed producers when loop callback registration cannot run.
- Current contained validation passes fourteen owner/result-custody cases and
  two actual blocked-read/checkpoint consumers on Python 3.10.20. Unknown
  custody remains unknown; observing cleanup failure is not permission to
  release its resource. Original source review/CI/merge gates remain open.

### 2026-11-03 - Cooperative client IO and callback-independent worker settlement
- Address the latest five source findings: source checkpoints now reach
  capability/cache reads and async materialization after pacing; version-1
  library preparation peers remain metadata-only for async source discovery.
  Transport frames and existing IO limits remain unchanged.
- Custom awaitables fail closed with retained unconfirmed producer custody.
  Worker settlement no longer depends on an owning-loop callback: unstarted
  coroutine results close, and unsupported loop-awaitable results remain
  explicitly unconfirmed. Rejected tasks have strong custody until settlement.
  Observable native futures keep their existing tracking during handoff.
- Current contained validation passes ten owner-boundary cases, six coupled
  native controls, the actual scheduled-client checkpoint consumer, six
  source/delegate/legacy consumers and five native/wire compatibility controls.
  Python 3.10.20 and unchanged 180/600 bounds were exercised. A mistaken
  nonexistent test selector was refused; only the corrected actual packet
  counts as validation.
- Current-head review, required CI, managed merge and all operational
  qualification remain open; acquisition stays deferred under #9535.

### 2026-11-03 - Portable owned-task cancellation and completion DTO boundaries
- The latest review distinguishes operation-created task cancellation from
  already-cancelling external tasks. Operation-created tasks now track accepted
  cancellation on every supported runtime while preserving native inspection
  where available; unknown external task cleanup is not cancelled again.
- Client completion values remain DTOs. Unsupported producer-bearing completion
  values fail closed with retained unconfirmed settlement before their client,
  rejected-client or native parents settle. Original late cleanup failures and
  producer handles remain available; no completion DTO proves source release.
- Four new actual Python 3.10 consumers, nine coupled ownership controls and
  three actual Python 3.11 facade/native consumers pass under unchanged bounds.
  The current full installation contract passes all thirteen plugins. An earlier
  concurrent installation audit encountered a disappearing generated test input;
  that failure is not counted as proof. Serial validation after preparation
  passes without changing the audit, deleting retained inputs or repairing runtime.
- Fresh current-head source review, required CI, actual merge and all original
  operational acceptance remain open.

### 2026-11-03 - Cross-runtime cancellation and late producer results
- The current-head review found four more bounded source issues: cancellation
  state unavailable on Python 3.10, native futures returned as ordinary values,
  awaitables returned after caller withdrawal, and unbounded on-loop header
  copies. Keep the actual review gate open until their corrected source clears it.
- Withdrawal now conservatively retains tasks when cancellation state cannot be
  established. Actual native futures remain tracked to producer settlement,
  including original cleanup failures. Late worker awaitables are classified
  on the original loop before worker settlement; withdrawn unstarted coroutines
  close without starting IO. Scope/revision pins use bounded schema fields.
- Seven focused controls passed on Python 3.11.15 and five passed on the actual
  installed Python 3.10.20 through the contained runner. The latter interpreter
  lacked pytest; its existing managed test environment was prepared through the
  normal runner, without downloading Python or updating an installed runtime.
  Final current-head review/CI/merge and operational qualification remain open.
- Final follow-through also passes seven current actual Python 3.10 controls,
  including native futures returned by both worker and client, plus seven
  actual Python 3.11 facade/native consumers. The current literal installation
  contract passes all thirteen plugins; no runtime installation is inferred.

### 2026-11-02 - Nested clients and terminal drain retain actual custody
- The next #9928 review found nested scheduled-task cancellation forwarding,
  opaque executor wrappers misrepresenting native completion, and new cleanup
  work registered after drain's initial snapshot. These are concrete remaining
  source gates, not a reason to waive the review.
- Nested client results now use the same tracked wait path. Unsupported opaque
  asyncio futures stop admission and retain explicit unconfirmed settlement;
  cancelling their wrapper cannot prove native drain. Supported blocking work
  continues through the supplied executor and actual native completion.
- Drain rechecks work registered during cleanup under its original absolute
  deadline and coordinates late registration with terminal settlement.
  Three new focused consumers, ten coupled owner controls and seven actual
  client/native facade cases pass. A preceding aggregate preparation timeout
  is retained as a failure, followed by separate preparation and actual tests;
  the 180/600 bounds are unchanged.
- Acquisition/resource-owner capacity and operational acceptance remain open.

### 2026-11-02 - Current-head cancellation and selection follow-through
- The exact-head review of `0dd1a69c8e` found four additional concrete races:
  repeated client cancellation interrupting cleanup, successful results accepted
  after expiry/withdrawal, already-started rejected client work escaping drain,
  and direct inspection requests mutating before queued snapshotting.
- Client invocation now registers custody before starting work. Withdrawal is
  idempotent and preserves client cleanup; rejected started futures remain in
  the same owner accounting until terminal settlement. Both result paths
  recheck admission, and direct inspection pins selected scope/revision.
- Six new focused owner regressions and eighteen retained owner controls pass
  in bounded packets. Six actual facade/client consumers pass, including
  synchronous wrappers returning scheduled tasks on their original loop.
  One combined control packet hit its 180-second limit; it is not passing proof.
  The three six-case control packets subsequently pass without raising limits.
- Fresh current-head review, required CI and managed merge still gate this
  source candidate. Acquisition and all actual operational acceptance remain open.

### 2026-11-02 - Prepared admission spans materialization and source execution
- Address the remaining #9928 findings within the existing source lifetime:
  pin validated manifest ID/scope/revision before queued copying, fence public
  synchronous access after async binding, and reject binding during active sync
  work. Internal worker entry remains explicit, not a caller permission flag.
- The same admitted operation now begins before capabilities/materialization.
  Actual client IO stays on its original loop, with assembly/validation/copying
  in the caller's existing executor. Actual client tasks and native preparation
  remain retained through cancellation and terminal drain; no new lifecycle,
  queue, posting ledger, service or default producer is created.
- The complete source-owner packet passes 13 cases and focused actual
  facade/client consumers pass nine, including coherent queued-manifest mutation,
  busy-before-client-IO, paced reads bounded by source admission and cancellation
  during retained CPU preparation. Bounds remain 180/600; one cleanup-precedence
  regression was fixed and its failed packet is not counted as passing proof.
- Acquisition and operational Plan/Validation gates remain open. Independent
  current-head review, required CI and real merge still govern this source slice.
- Subsequent source review caught four lifecycle/API edges: work registered
  after operation exit, native metadata chunks missing withdrawal checkpoints,
  keyword-form retained selections and withdrawal during argument copying.
  Atomic registration fences, per-chunk checkpoints and post-copy validation
  address those paths without changing acquisition or execution ownership.
  Three focused owner cases and three actual native/tool/CLI consumers pass.
  A preceding aggregate preparation timeout is retained as a failure, not
  counted as test proof; the supported separate preparation pass succeeded.

### 2026-11-02 - Current prepared-source candidate green; review still blocks completion
- Current source head `f8662a63422a3c97089a9807864720afb77a547b`
  is published on #9928 and all required CI is green (run 41485244670).
  Generated archive conflicts were reconciled by regeneration from combined
  source, preserving upstream footprint semantics and owned source history.
- The latest independent review identifies three remaining issues: pin the
  validated retained-manifest identity before queued snapshotting; prevent
  synchronous access from bypassing the selected async lifetime; and reserve
  source admission/deadline before metadata materialization while keeping client
  IO on its existing loop and costly preparation in retained workers.
- These are actual review gates, not advisories to waive. #9928 is OPEN and
  unmerged; the prepared-only slice and original effort are not Done. Continue
  their source fixes, targeted consumers and fresh current-head review/CI before
  managed completion. Acquisition and all operational Validation items stay open.

### 2026-11-02 - Final prepared-source lifecycle and source packaging follow-through
- The next #9928 review confirms seven prior findings resolved, then identifies
  additional source-lifetime and preparation edges. Enforce one async binding
  per selected source lifetime, pass absolute cleanup-inclusive native budgets
  before launch, and perform snapshot/selection/response work inside admission.
- Queued withdrawal skips the owner checkpoint and attempts actual native
  cancellation; successful request withdrawal is distinct from executor shutdown.
  Async attachment timeout returns incomplete/local-refs-possible/unconfirmed,
  retaining actual work for drain rather than manufacturing settlement.
- Required CI exposed stale caller-lifetime packaging. Regenerate its canonical
  source archive and 13 adopter copies through the existing installation-context
  tool, then refresh only the MCP scripts producer digest with the owner tool.
  Footprint semantics and contract revision remain unchanged; no installer,
  updater or running service was invoked.

### 2026-11-02 - Prepared-source review corrections and existing executor binding
- The fresh #9928 review confirms the original ten findings resolved, then
  identifies further lifecycle, cache, byte-input and source-admission issues.
  Correct these in the same source candidate; acquisition remains deferred.
- The normal host now supplies its existing owned thread executor. Only that
  executor's native future can prove cancellation before launch; loop bridge
  cancellation cannot release native custody. Caller waits honor the original
  admission deadline while the actual worker remains retained for drain.
  Blocking owner checkpoints execute in the worker, not on the event loop.
- One-shot metadata views preserve the verified generation cache while omitting
  async source. Oversized byte inputs refuse before base64 allocation. The unused
  generic Git capture extension is removed, leaving the full upstream Git wrapper
  unchanged, including its newer observation-deadline behavior.
- Focused contained controls pass 12 byte/default-text cases, 10 prepared-source
  ownership cases and three actual native/async/CLI consumers. Source admission
  refreshes only the two changed shared-process hashes, preserving unit nodes,
  coverage targets and budgets. Independent current-head review/CI/merge remain.

### 2026-11-02 - Prepared-only implementation scope; acquisition remains open
- #9928 is narrowed to prepared source and owned async execution. Acquisition
  is deferred pending resource-owner capacity admission under #9535. Remove the
  experimental fetch API, constructor binding and tool shape rather than hiding
  an unbounded implementation; the original general Git fetch path is unchanged.
- Independent review fixes retain a single physical source execution without an
  internal request queue, admission-bound absolute child deadlines and native
  completion/cleanup handles outside cancellable async wrappers. The one-shot
  CLI refuses async source lifetime adoption; the actual async tool host keeps
  its original loop and terminal-drain obligations. Bounded process input gains
  byte-preserving stdin without changing its default text or cleanup contracts.
- Prepared/async source acceptance still requires the final narrowed consumer
  controls, independent current-head review, required CI and actual merge.
  Acquisition and original Phase 4/live Validation Plan remain OPEN; no actual
  owner/tool-host/v2-reader adoption, live ADO review, serving or rollout is implied.
- The narrowed prepared/async owner packet passes eight contained cases; the
  final cancellation/error-observation control passes two focused cases without
  orphaned future warnings. Byte-exact/default-text controls pass 11 cases and
  actual native/async/one-shot CLI consumers pass three. Setup was prepared
  separately using the supported runner; all actual suites retain 180/600
  bounds. Earlier aggregate setup interruption is not passing proof.
- Source comparison confirms the original general Git fetch and four credential
  helpers are unchanged. Acquisition-only review paths are removed, not silently
  excused or retained behind capability flags. Current-candidate source gates
  and independent review remain required before #9928 can land.

### 2026-11-02 - Source-owner candidate held at actual capacity boundary
- Draft #9928 implements the admitted APIs as a source candidate, not an
  accepted or merged slice. Initial synthetic packets pass 12 source-owner
  cases and all 26 tool/client cases in bounded packets. Those results do not
  discharge the ten current-head review findings or required CI.
- Review identifies a real boundary gap: depth-one fetch includes unchanged
  trees/blobs before inspection bounds apply. Stream capture limits and the
  existing execution deadline do not bound Git's on-disk input. The existing
  resource owner must supply actual pre-write transfer/storage capacity custody;
  this candidate must not fabricate a quota issuer or another transfer client.
- Two bounded continuations remain: bind a real capacity-protected acquisition
  seam through that resource owner, with reviewed contract detail before
  realization; or retain prepared-only source while a named owner handles
  acquisition separately. Neither silently closes the original acquisition
  objective or permits use of the current draft.
- Other active review work includes admission deadlines, independently retained
  worker results/cleanup handles, bounded/headless credential discovery, CLI loop
  lifetime, byte-input compatibility, configured remote names and error mapping.
  The required guard also found one line beyond the Git module ceiling.
- Generated dependency-input cleanup reported a Windows file lock during local
  validation. Its input artifact remains retained and excluded as generated
  source by the canonical staging-name pattern; nothing was deleted, repaired
  or declared cleaned. Interrupted preparation/full packets are not passes.
  The static install contract passed against an exact clean tracked archive.
- Keep #9535 and this effort Active. No current resource/credential/tool-host
  adoption, live source fetch, backend effect, installation or rollout occurred.

### 2026-11-02 - Source-owner API admission merged; realization in progress
- #9907 merged as `f6858bdffe06c724d193ef15caace59c889d3775` from head
  `7f7a057817f0435d813c9d6a4ed56bc9836ae9a7` after exact-head approval and
  required CI success. The prior tool acceptance journal is now upstream.
- Realize only the admitted existing Git/source/lifetime APIs with synthetic
  selected repositories and actual client/store/tool consumers. This is not
  a resource selector, live fetch, installed-host adoption or rollout.

### 2026-11-01 - Exact acquisition and async source owner API proposed
- Continue #9535 through the bounded
  [existing source-owner API admission](source-owner-api-slice.md).
  Existing default-base/full-remote preparation is not reused as exact review
  acquisition; the selected Worktrees Git owner and source lifetime gain
  optional exact-object and owned async execution seams.
- Dedicated shallow storage and terminal drain protect actual Git/caller
  custody. Resource selection, credentials and installed/live adoption remain
  with their existing owners; no operational action is admitted by this plan.

### 2026-11-01 - Tool/read source acceptance merged; operational owners remain open
- #9845 merged as `620efadfb542e64bd8d999bd0f2b28344193aab5`
  from head `5dbc3b7c084a5c88f4e80a870ef555f74500d260`. The exact-head
  Copilot review was COMMENTED with no open issues; all five published findings
  were resolved. Its remaining overview cache advisory was assessed against
  the guarded LRU promotion and passing actual async-client eviction control.
  The owner-authored clean-comment policy and ordinary managed completion
  applied, with required current-head CI green.
- Final bounded packets pass all 25 tool/frontdoor cases and all 35 retained
  source consumer cases. Earlier compatibility packets pass 65 CLI/native
  cases and four Git environment controls. These are contained synthetic
  consumers, not installed-host, actual credential or live reviewer proof.
- Review fixes bind nested source scope/revision, coalesce initial discovery,
  translate settled Git IO limits, validate cache IDs and preserve reads after
  concurrent eviction. Source consumers cover malformed blob framing/hashes,
  metadata mismatches and text/binary/symlink/gitlink/absent/container values.
- The optional review-nudge workflow failed before requesting review because
  its PR-event timestamp check refused the input. Explicit current-head review
  completed; no required failing check was bypassed or workflow repaired.
- The bounded tool-surface source acceptance is complete. Exact shallow source
  allocation/fetch and owned async source execution/drain APIs remain unavailable;
  corresponding capabilities are not advertised. Existing resource, credential,
  tool-host and reader/lifecycle owners must qualify actual adoption. No backend
  call, runtime installation, service activation or rollout was performed.
- Keep this effort Active: original Phase 2/3/4 operational items and the live
  Validation Plan remain unresolved. First-touch installed-host and live external
  tiers were not exercised because this continuation admits source-only tests,
  not installation, real backend effects or serving adoption.

### 2026-11-01 - Reviewed tool/read source realization
- #9832 merged as `a3c3d1bf977256b20454f2e61c5d576a3a8a2b51`
  from head `c183a42fb55b3248fa9f1b600762201ebfbdf3c0` after actual approval
  and required CI success. Implement its optional existing-CLI/tool façade over
  the current workspace clients and exact retained-source reader.
- Actual source CLI/module, tool dispatch, atomic owner and local Git consumers
  pass 79 cases with existing CLI/native consumers. Existing source-inspector
  controls pass 24 cases and Git environment alias/isolation controls pass four.
  Source dependency failures exposed a heavy registry/auth import in the prepared
  reader; extract the existing pure environment helper with original aliases,
  not another credential client or added production dependency.
- Exact shallow source acquisition remains unsupported: broad default-base
  preparation/full-remote fetch is not a narrow review object factory. Actual
  registered resource selection/preparation and host adoption remain external;
  this source work performs no backend, service, installer or credential action.

### 2026-11-01 - Read completion disposition source boundary
- #9822 merged as `a8bf25cf135cdf4f6a50df971fe13167464ff16b`
  from head `0f5074866439cc09f08f003ca60aef2f8e19e253` after actual approval
  and required CI success. Nine focused contained controls pass; no unrelated
  settled suite was rerun. This is source publication, not legacy/live repair.
- A synthetic source check found that an explicitly late native read DTO could
  still be parsed when the separate operation budget remained positive.
  Refuse that read at the existing owner boundary; buffered complete-looking
  JSON, empty output or a terminal status cannot become readiness/effect proof.
- Source controls retain preflight actions as unattempted and earlier confirmed
  receipts after a failed readback. No backend retry, legacy adapter repair,
  runtime change or budget modification is admitted by this compatibility fix.

### 2026-11-01 - Source acceptance follow-through merged
- #9819 merged as `a9f5b53e0766b1a355a443037a37aa0ef3a61378`
  from head `f8e565f822b972ef77ab7f5c41a1a9e61f2ebfcf` after actual approval,
  both findings resolved and required CI success. Direct scope/descriptor
  tests assert their early refusal stage; the checksum control keeps generation
  content valid and changes only the declared transport hash.
- The bounded service/client source acceptance is resolved. Original Phase 4
  and operational Validation Plan remain open; keep this effort Active and
  retain #9535/workspace custody. Existing adopter/lifecycle owners must qualify
  real contexts/readers/source acquisition before operational tool or live use.

### 2026-11-01 - Bounded workspace integration merged; original objective Active
- #9795 merged as `32a6539dc31795cdb07e89ed2f9cb120e2fcabe4`
  from head `139eb80091fc63e078ea28c4fa696901cad6cd18` after actual current-head
  approval, all three published threads resolved and required CI success.
  Unpublished overview findings were assessed and corrected as well.
- Final unchanged contained packets pass 166 workspace/read-owner/Gateway/client
  controls and all 45 service controls. A combined packet's three-second
  parallel-reader startup timeout is tracked in #9815; its exact unchanged
  control and entire service file pass separately. Failed combined packets are
  not passing proof, no selected test was omitted, and no budget was widened.
- Direct adversarial wire scope, generation ID, content hash and truncated chunk
  consumers also pass; the final focused workspace/Gateway/client/owner packet
  passes 170 cases, alongside the same 45-case service packet. This completes
  the bounded source slice's validation, not the original operational objective.
- Source read buffers stay bounded and scope-bound; identical publication is
  revalidated without quadratic read work. Actual Fleet challenge pacing,
  concurrent discovery ordering, SDK no-send/unknown stages, owner denial,
  corrupt state and owner payload limits preserve honest outcomes.
- This realizes the bounded source integration only. Current-owner read/write
  factory adoption, actual compatible running readers, source acquisition,
  operational tool exposure, eligible ADO end-to-end review, concurrent real
  reviewers and separately authorized serving/release/rollout remain open.
  Large remote submit/source envelopes beyond the physical frame are explicitly
  unsupported in this first wire; native capacities remain independent.
- No backend call, installer, service activation or credential change occurred.
  Keep #9535 and this effort Active; do not finalize or infer original completion.

### 2026-10-31 - Existing-owner service/client source realization
- #9787 merged as `5a47a3b278b614f0f6422cd115c21403113a718d`
  from head `a2d61dfa6b2123c9a6287af37e8e496234f0fd05` after actual approval,
  resolved compatibility finding and required CI success. Kept strict old watch
  capability responses unchanged rather than adding an incompatible field.
- Realize optional workspace operations inside the existing gateway/service
  lifecycle, native and existing Fleet clients, protected read/executor owners,
  atomic generation cache and the same durable ReplayStore. Immutable generation
  framing keeps the physical transport limit unchanged; oversized submit refuses.
- Initial contained packet passes 173 actual source consumer controls, including
  13 workspace integration cases and unchanged gateway/client/service controls.
  Real store/client/handler cases cover retained materialization, section deltas,
  partial evidence, concurrent CAS, request disconnect/drain, unknown submission
  reconciliation, old strict readers and missing/unsupported capabilities.
- Actual backend/source acquisition, current protected owner adoption, running
  compatible v2 readers and installed serving/release/rollout remain unqualified.
  No operational command or standalone callback deployment is introduced.

### 2026-10-31 - Protected source executor merged; integration remains open
- #9745 merged as `eb6d6e3fe007aeb07582c31d8daa4e2604cfeb45`
  from head `b547d14e2e56bf519c0bb68dc3c9fea78cbd5a80` after actual
  current-head approval, all five published threads resolved and required CI
  success. Unpublished overview findings were also assessed and fixed.
- Final source consumer validation passed bounded packets of 24 new boundary,
  36 original executor and 85 durable store/replay cases. The interrupted
  combined packet is not passing evidence; no test or IO budget was widened.
- Source-only Phase 3 realization is complete. The canonical effort remains
  Active: service/client capability and materialization integration, existing
  owner adoption, actual source acquisition, live eligible ADO end-to-end review,
  concurrent reviewers, and separately authorized serving/release/rollout
  qualification are unresolved. No backend call or installation was performed.
- Next integration decision belongs with the existing PR service/resource and
  adopter owners: qualify their real pinned write-context factory and running
  v2 reader support before exposing these library operations. No operational
  command, replacement transport, issuer or lifecycle owner is inferred.

### 2026-10-30 - Protected owner/provider executor source continuation
- Implement the finite executor over the merged `ReplayStore`, not a new
  ledger/effect owner. Native serializers/shared reader use one existing
  protected, current write-credential transport with actual material binding.
- Check native authorized principal, exact current source range, action-relevant
  discussion/ownership and caller policy before and after durable in-flight
  admission. Preserve native response IDs and conservative unknown states;
  marked native thread attribution is read-only, never equal-value inference.
- Keep backend IO outside the shared store lock and preserve other reviewers,
  completion presence/values and metadata/source observation clocks. Source
  fixtures are synthetic; actual transport/owner adoption and live effects
  remain external and unqualified.
- Initial contained protected-executor/new-store/original-replay packet:
  109 passed, including 24 synthetic transport consumers. The native source
  adapter creates no HTTP/auth client, and no installed operational command
  or write-context adoption is claimed.
- Review required explicit handling of confirmed own native vote-system deltas
  and retention of known reviewer IDs from incomplete/contradictory vote replies.
  Twenty-nine source transport cases pass, including other-voter rejection and
  no attribution/replay of an unknown vote despite matching current values.
- Reuse canonical raw native vote identity resolution before normalization,
  accepting indexed-only identity evidence and string system-comment enums while
  rejecting conflicts. Retain bounded write-reply IDs unconfirmed after a late
  response or malformed author, without reporting success or dispatching again.
- Follow-up review hardening rejects singleton continuations, duplicate native
  iterations and malformed commit objects, preserving structured action states.
  Validate each response/readback ID independently and retain usable partial IDs;
  new-thread anchors/types and new-comment parent/type drift cannot become an
  expected own-effect baseline. Final bounded packets pass 24 new controls,
  36 existing executor controls and 85 existing store/replay controls. A combined
  executor packet exceeded its unchanged wall limit; these separate packets,
  not the interrupted packet, are the passing proof.

### 2026-10-30 - Existing-store Phase 3 data realization
- Merged #9731 as `5b4e8770cf18e0fb3cab202dc3fca12ada28640c`
  from source head `6cdc6387305c42764b80d72927407f80e1e18947`
  after actual current-head approval, resolved review threads and passing
  required CI. Final contained new-owner/original-replay/cache packet:
  110 passed with unchanged test/IO budgets.
- This completes the data slice only. The next original source item is the
  protected owner/provider executor with same-write-credential principal
  binding, action-relevant discussion/revision freshness and trustworthy
  effect-specific reconciliation. Actual backend/live serving qualification,
  source fetching and separately authorized rollout remain unresolved.
- Extend the actual `ReplayStore`, its existing file/lock/atomic writer and
  namespace/service binding with explicit outer v2 adoption and review data.
  Preserve the inner replay codec and the other namespace on every transaction.
- Add bounded selected-intent validation, immutable operation fingerprints,
  reserved receipt growth, ordered durable in-flight fencing and native
  receipt/partial-ID retention. These APIs perform no backend effect and are not
  a permission grant or a protected writer/reconciliation adapter.
- Real file/legacy-reader/source consumers validate reader-lifecycle exclusion,
  native/service restart, replay coexistence, no blind replay after uncertain
  persistence, original owner-denial propagation and full-capacity persistence.
  Final contained replay/cache/new-owner packet passed 94 cases with unchanged
  budgets, including pending-growth admission/acknowledgement, comment-only
  selection and cache rebuild with an unknown review in the same owner file.
- Fixed review findings about replay growth double-counting and unsupported
  `COMMENTED` vote actions. An existing disconnect-consumer cold dependency
  import timed out once; its unchanged narrow selector passed three cases,
  then the entire unchanged-budget consumer packet passed 94 cases.
- Subsequent review required counting actual retained baseline bytes separately
  from pending-event growth, retaining old `COMMENTED` data without admitting
  new no-op vote intents, and target/principal-specific receipt coverage.
  Twenty-seven real-store controls now pass, including tight-capacity baseline/
  event cases and restart after reply/edit/verdict confirmations or mismatches.
- Fund unknown-baseline promotion together with the first firing event before
  accepting a waiting registration; once that noncontinuous event is frozen,
  preserve its actual bytes without reserving another event. The empty-baseline/
  large-firing-event regression passes within a tight configured store capacity.
- Recheck current-owner authority after lock inspection immediately before a
  mutation and after admitted persistence before exporting its result. Source
  controls distinguish pre-mutation withdrawal (no write) from withdrawal during
  an admitted atomic commit (denial with durable readback, not fictional rollback).
- Finish owner-envelope encoding/validation before the last replay mutation
  guard. Withdrawal during that preparation is refused before the atomic writer
  starts, rather than persisting then reporting an avoidable denial.
- The original credential/principal/discussion freshness, actual effect-specific
  reconciliation, executor/provider integration and live serving qualification
  remain open. No new ledger, issuer, daemon, hosting repair or rollout is made.

### 2026-10-30 - Phase 3 contract accepted; source realization next
- Merged #9724 as `c8292442e6eec8ed84e800afd137d05803554e69`
  after current-head review had no remaining Medium/High findings, all threads
  resolved, the final advisory was assessed and required CI passed.
- Fixed actual write-credential/principal binding, action-relevant discussion
  freshness, replay/receipt capacity reservation, identity-versus-namespace
  terminology and the existing lifecycle owner's legacy-reader conversion
  prerequisite. No new issuer, delegate gate, service or ledger is selected.
- Existing `ReplayStore`, `watch-replay.json`, its lock and atomic writer own
  both namespaces. The inner replay codec stays v1; explicit outer v2 adoption
  preserves existing state and fails closed for unsupported readers.
- Realization begins with explicit adoption, durable selected intent and
  reserved receipt growth under that owner. Backend IO remains outside bounded
  shared-store transitions with durable unknown-state fencing; subsequent
  commits reload current state and preserve concurrent replay updates.
- Whole-envelope rewrite/fsync cost near configured capacity remains a concrete
  implementation qualification item, not a demonstrated latency guarantee.
  Original Plan/Validation, source/live adopter qualification and serving
  rollout remain unresolved. The effort stays Active.

### 2026-10-30 - Exact source contract and implementation continuation
- Implementation #9708 merged as `71ea35ed429a57d41808c7c2f6693446c77a822c`
  after actual current-head approval, all review threads resolved and passing
  required CI. Final contained source/tree/native-evidence controls: 101 passed,
  two existing opt-in skips. The source-slice acceptance is resolved, not the
  broader Phase 2, Phase 3 or end-to-end objective.
- Next original source work is explicit submission/reconciliation admission:
  reuse the existing PR storage/provider owners, keep durable effect receipts
  separate from cache, preserve unknown writes and native platform identities,
  and do not wrap the legacy string-returning provider submission primitive as
  if it already provided safe partial-outcome or replay semantics.
- Contract #9703 merged as `5267c7010200a53acaee48dfe9e9e6876a2cb790`
  after an actual current-head approval, resolved feedback and passing CI.
  Corrected the distinction between absent paths and existing zero-byte blobs.
- Implement the admitted Worktrees local source owner and separate PR-domain
  attachment envelope over already prepared objects. Extend the existing bounded
  process owner with opt-in exact binary capture; preserve default text behavior,
  lifetime cleanup and per-stream limits rather than adding a second owner.
- Initial contained controls: shared process owner 88 passed / 12 platform skips;
  source/tree contracts 52 passed / 2 existing opt-in skips. Final source and
  malformed-result controls remain in progress; this is not effort completion.
- PR #9708 review identified four legitimate mapping/effect/aliasing/performance
  findings. Protect the validated scope from in-place owner request mutation,
  require a common-side object for original paths, disable internal Git hooks
  through the existing Worktrees mechanical policy, and batch tree/blob IO.
  Twenty actual synthetic source controls pass, including hostile owner mutation,
  a real reference-hook witness, misleading rename coverage, 108-path bounded
  process counts and deep Windows ref paths. Fix the two CI source-admission/
  generated-archive failures through their existing manifest/generator owners;
  no failing gate is waived.
- The first four findings cleared re-review. Fix the two subsequent findings
  with explicit symbolic-ref refusal/no-dereference publication/readback and
  file/directory-transition mapping. Twenty-four native synthetic source cases
  now pass. The required Linux unit job is confirmed successful at the repaired
  source head; an optional local Windows full packet did not complete inside
  its declared unit budget and is not claimed as qualification.
- The remaining CI guard requires an append-only MCP scripts-producer footprint
  revision for the regenerated shared caller-lifetime archive. Advance only that
  producer through the footprint owner's digest/delta functions, preserving
  existing effects, profile, recognizers and all published history.

### 2026-10-30 - Priority cursorless native change paging
- Merged source PR #9697 as `eef6ddbd87f1c708a6ac334fa622f1dfa7abf44e`
  after 112 contained tests, lint/install-contract gates, passing required CI
  and assessed review. Fixed the review's documentation-impact omission.
  Publication is not release, installation or live-owner qualification.
- Preserved the open cache implementation PR and its remaining review findings
  while isolating native response compatibility under the same source objective.
- Native change pages may omit both continuation fields. Probe with the actual
  consumed-record offset and unchanged requested page size until an explicit
  empty page; never infer completion from a short nonempty page.
- Keep partially supplied/malformed cursors, repeated pages, nonadvancing cursors,
  HTTPS/redirect, deadline and payload/record/page holds unchanged. Synthetic
  credential and protected-owner paths prove reader-to-generation completeness
  only after a real terminal witness, with owner checkpoints on physical pages.
- The separate warm-host large-response framing gap is already tracked in
  #1803. It is not fixed or broadened into this source slice; no installed
  transport, authentication or service state is changed.

### 2026-10-30 - Resume owned cache review after native compatibility
- Restored the held #9693 implementation onto the merged compatibility base.
  The original cache issue/PR remain owned; no competing cache PR is opened.
- Address the two remaining review findings through explicit lock-held staging
  recovery and post-retirement tombstone reclamation. Preserve unrelated-file
  refusal, uncertain-clear ordering and replay/operation receipt isolation.
- Merged #9693 as `f337b407a4d799544961ff5c12be6a2e83db6ab7` after both
  remaining findings were fixed, 69 contained cache/workspace controls passed,
  lint/install-contract gates passed, and the fresh current-head review
  explicitly approved with no active issues alongside passing required CI.
- The source-only cache subtask is complete, not this effort or Phase 2.
  Continue the original exact-source attachment contract/implementation next;
  submission/reconciliation and actual adopter qualification remain open.
  No release, installed runtime, backend effect or service activation is claimed.

### 2026-10-30 - Priority native nullable-properties compatibility
- Isolated the normalizer correction from the unpublished cache implementation,
  preserving that cache source checkpoint for continuation.
- Native discussion property bags may validly be null. Preserve that explicit
  null separately from absence, retain existing dictionary filtering, and still
  reject scalar/list bags. Wholly synthetic fixtures exercise actual generation,
  source CLI load and offline comparison, not a bypassed record normalizer.
- The focused source packet passed 68 cases. Backend qualification/retest remains
  with the existing authorized owner; this source lane makes no claim about a
  particular live failure frame and performs no live backend or auth changes.
- #9689 merged as `216d31d4acd897013ad2a3411442a8c3514d97d4` after
  current-head Copilot approval and required green checks; the contained focused
  packet also passed 68 cases. Re-read the parent plan and retained all remaining
  live/source/cache/submission acceptance items.
- Prepared a committed-source SDK archive for the adopter's captured-data and
  read-only retest. That test, not the source correction alone, determines the
  particular live outcome. Cache continuation remains preserved and separate.

### 2026-10-30 - Cache contract merged; bounded storage source
- #9685 merged as `92473fa43ebcbdf27303c15932735734b4fb9d21` after
  current-head Copilot approval and required green checks. Re-read the canonical
  Plan/Validation Plan and reviewed storage contract before implementation.
- Implemented explicit private/native or service-embedded generation storage
  under the dedicated cache child, reusing atomic JSON and operation locks.
  Complete target-scope keys, immutable objects and CAS pointers retain prior
  state on conflict/quota/pre-replace failure and expose post-replace uncertainty.
- Added retained lookup, explicit valid-cache rebuild with durable pointer
  tombstones, namespace/service/descriptor checks and linked-path refusal.
  Existing replay and unknown-operation sentinel bytes remain untouched.
- The source packet passed 82 cases across real file/lock/concurrency/recovery
  controls and existing generation/owner tests. No provider, daemon, live backend,
  installed-cache adoption or operation effect was invoked.
- Resumed the preserved cache checkpoint after the isolated native compatibility
  correction. The current cache/generation/owner packet passed 87 cases while
  retaining the merged nullable-properties behavior.
- Review found that large scope strings could produce an unreadable current
  pointer despite fitting storage quota. Added a pre-write encoded-pointer bound
  and proved refusal leaves both artifact sets/current lookup/rebuild intact.
  The updated source packet passed 88 cases and contained cache controls passed 20.

### 2026-10-30 - Protected embedding merged; next cache contract
- #9676 merged as `69064505eb9db002e462f000bcf4d8aa42ab4f47` after
  current-head Copilot approval, resolved feedback and required green checks.
  Review fixes covered malformed generation comparison, final identity-switch
  refusal and unchanged in-collection owner permission errors.
- Re-read the parent Plan/Validation Plan. The current source packet passed
  205 cases; contained validation covered 141 Worktrees and 63 PR-domain cases,
  followed by 29 final owner-propagation controls. These are source receipts,
  not actual owner/live qualification or installed rollout.
- Existing backend permission and input gates remain authoritative; context
  isolation is not an extra permission or delegation-time/read-count limit.
  Interface unavailability is distinct from an actual backend permission denial.
- Proposed the next bounded immutable-cache contract, reusing current JSON,
  atomic persistence and lock ownership without a new service/database or
  operation ledger. Implementation awaits that contract's review.

### 2026-10-30 - Protected owner embedding source
- #9670 merged as `9466727cd34e9eed526dc60e1dc4c7b78db4c05d` after
  current-head Copilot approval and required green checks. Re-read the parent
  plan before implementing the reviewed generic contract.
- Added a strict small owner request, protected binding/handler callbacks and
  explicit owner work/payload limits. The offline inspector reports no
  operational owner or backend access; it cannot authorize an operation.
- Reused the native acquisition orchestration through an owner reader seam,
  without a credential DTO, issuer or second HTTP/pagination implementation.
  Added local comparison of returned immutable generations.
- Made the principal decoder/metadata explicit and shared: only full native
  `connectionData.authorizedUser.id` establishes effective scope. Delegated
  `authenticatedUser.id` may differ and cannot be a fallback. Both profiles
  carry synthetic positive and refusal controls for that distinction.
- Generic component, scope/authority-loss, budget/payload, parser and delegated-
  identity controls passed: 198 in the owned source environment, then 140
  Worktrees and 58 PR-domain cases through the contained runners. The install
  contract gate also passed. Actual protected
  owner transport/adoption is still an external qualification prerequisite;
  no live ADO call or deployment occurred in this source lane.
- Review corrections reject correctly hashed but structurally malformed
  generations before comparison, with structured CLI errors, and prove that a
  principal switch seen only by the final identity probe prevents publication.
  The current source packet passed 204 cases, including unchanged propagation
  of an actual owner permission denial separately from interface unavailability.
- A cold native multi-helper fixture exhausted its old outer setup-inclusive
  budget after one synthetic request. Its bounded outer fixture/cleanup allowance
  now covers cold SDK/venv startup; production credential/owner work deadlines
  are unchanged. Re-ran the native controls and complete focused packet.
- Clarified that agent/process context isolation is not an extra permission,
  issuer, provenance, read-count or delegation-time requirement. The embedding
  reuses existing authorized owner gates; its explicit work/payload contracts
  remain separate.
- Follow-up review found the provider checkpoint wrapper still reclassified an
  actual `PermissionError`. Removed that conversion and proved an in-collection
  revocation preserves the original owner exception and stops further reads.
  The updated complete source packet passed 205 cases.

### 2026-10-30 - Acquisition merged; live owner adoption remains gated
- #9667 merged as `14ef6f358ad3dfa0991ea0e9bcfeca63d0172755` after
  current-head Copilot approval, resolved feedback and required green checks.
  The current source packet passed 134 cases; final contained acquisition
  controls passed 21 cases after the pagination correction.
- Re-read the canonical plan. The acquisition source is delivered, not a
  completed live ADO review or campaign. Publication does not install an issuer
  or make an owner API available.
- The credential consumption shape and full ADO principal namespace are now
  explicit. Authentication or secret retrieval alone cannot supply its missing
  policy/account/target authority; do not manufacture a typed binding.
- Proposed a minimal owner-executed read adapter through the existing owner's
  protected pipeline, retaining credentials there and reusing acquisition/
  normalization rather than creating another issuer or HTTP client. Generic
  contract review and actual owner implementation/adoption remain prerequisites.

### 2026-10-30 - Offline slice merged; acquisition implementation
- #9647 merged as `fdd60cfc27c6cf14c803e8b610c6462dbc9d6efe` after
  current-head Copilot approval, all five findings fixed/resolved, and required
  green checks including eligible units with coverage. The final contained
  workspace regression packet passed 39 cases; the isolated source CLI smoke
  passed without installed-runtime selection.
- Re-read this README and its remaining acceptance items. The offline slice is
  delivered; the campaign remains Active. Its reviewed acquisition amendment
  now admits the next finite source slice, not operational rollout.
- Implementing the provider-owned exporter using existing typed observe
  credentials and HTTP reader. Each new opaque credential is bound to an
  observed provider principal before PR reads; retained identity digests are
  operation-local, not a credential store or another issuer.
- Added fixed identity and iteration-change reads, explicit pagination evidence,
  fresh metadata/iteration bracketing and source-selected CLI capabilities.
  The contained acquisition/existing-observation packet passed 89 cases; all
  17 current exporter controls passed in the owned isolated source environment,
  including additional wrong-PR/scope and total-byte-budget negatives.
- Touched Python lint, quiescent install-contract and documentation-consistency
  checks passed. Actual source-module capabilities and a pre-network invalid-
  budget refusal passed. No live backend call, source attachment, submission
  or service effect has occurred; live qualification needs the caller's existing
  authorized typed observation-credential command.
- Acquisition review identified terminal-page replay being accepted as complete
  and the helper's fixed timeout exceeding the caller's remaining budget.
  Corrected replay detection before appending/termination and passed the shared
  deadline to the existing credential-command owner, preserving its bounded
  cleanup and unchanged legacy default. The focused source packet passed
  132 cases, including a real slow-helper retirement control.
- Clarified that the CLI consumes a credential DTO, not a shipped ADO issuer:
  adopters must supply their existing authorized owner/adapter. The expected
  principal is the full ADO `authorizedUser.id`, not an AAD identity or label.
- Follow-up review found that continuation `nextTop` was validated but not used.
  Subsequent page requests now honor both native continuation values, with a
  differing-page-size regression and explicit oversized-continuation refusal.

### 2026-10-30 - Offline read-generation source candidate
- #9641 merged after current-head Copilot approval with no findings and required
  green checks. Re-read this effort before starting the admitted source slice.
- Implemented the pure ADO adapter and strict offline module CLI, retaining
  scope, completion presence, discussion contents/deletions and revision binding.
- Focused contained validation passed 94 tests across the new workspace cases
  and existing CLI/native CLI contracts; touched Python lint and install-contract
  checks passed. Actual source-module capabilities and sample load passed without
  runtime installation or backend effects.
- The candidate has no live acquisition, source attachment, database publication
  or submission capability. Those obligations and real eligible ADO qualification
  remain open; offline source completion is not campaign completion or rollout.
- Follow-up input hardening rejects duplicate JSON fields; all 30 focused
  workspace tests pass. The local whole-unit packet found a Windows-incompatible
  POSIX signal fixture after 2,873 passing cases. Corrected its mocked signal
  namespace and refreshed only that admitted source hash; all 64 cases in the
  affected unit file pass. Full required-packet acceptance remains the ordinary
  CI gate; the failed local run is not passing proof.
- Proposed the next finite provider-owned acquisition slice for review alongside
  this source candidate; it retains existing transport and credential owners.
- A consumer reported 14 offline replay scenarios passing for the initial
  immutable candidate, including omitted policy evaluations and distinct absent/
  null/zero votes. This is not live acquisition or independently executed
  reviewer qualification.
- The source PR's first current-head CI passed, including eligible units with
  coverage. Its code review found five real input/revision issues: endpoint
  parser error disclosure, a newer nonmatching iteration hidden by historical
  matching data, unusable changed paths, non-round-trippable size bounds and a
  null sync baseline. Added focused fixes and regressions rather than treating
  the clean consumer replay as proof those edge cases were sound.

### 2026-10-30 - Source continuation admitted
- Source implementation was explicitly authorized, with incremental candidates
  for reviewer feedback; installation and live review effects remain separate.
- Re-read the canonical proposal and existing service/provider owners. Claimed
  the initial read-generation slice under #9535 rather than duplicating the effort.
- Reconciled the owning visions and specified the bounded first slice for review
  before implementation. This is not completion of the full workspace campaign.

### 2026-10-29 - Canonical planning capture
- Confirmed the effort slug, canonical source home and ADO-first slice.
- Claimed #9535 for planning/documentation only and checked existing related
  campaigns rather than assigning a second service/watch owner.
- Captured the operator direction and a clearly separated agent-recommended
  architecture and validation plan. Runtime and operational effects remain
  outside this capture.
