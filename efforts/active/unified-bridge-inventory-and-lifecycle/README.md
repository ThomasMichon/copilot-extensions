# Unified Bridge Inventory and Lifecycle

## Goal

> Check promotion status, and then continue into driving CLI and ACP handling.
> Agents are complaining about 503's reaching other agents across machines, so we need the unified handling, fewer onerous validations, and cleaner instructions in the skills and docs.

**Original goal (retained):**

> Update agent-brige's vision, make an effort captureing this intent/spark, and get to work implementing.

**Root outcome:** implement the approved, project-scoped Bridge inventory and
lifecycle described in the [inception](inception-transcript.md), with one
conversation identity across hosting modes and a separate potential-target
surface. This outcome statement is the agent's reading of the request, not
additional authority.

**Latest operator completion directive:**

> fix and deploy agent-bridge to properly see and resolve all sessions, and ensure the work unifying CLI and ACP session representations is DONE.

The existing author retains this root and its work in progress. Reconcile
current source, existing pull requests and their owners before further changes;
do not launch a competing writer. Deliver relevant source fixes through normal
review, required CI, merge and Main release, then coordinate authorized Bridge
rollout with the retained installer and per-host owners. There is no blanket
service or agent restart authority.

**Root acceptance:** one supported inventory, representation and resolver finds
and deduplicates actual CLI and ACP native conversations by durable identity and
handle. Supported reads and safe contact preserve hosting mode and exact session,
with truthful native delivery and receipt states. Include interrupted and resumed
sessions and explicit unreachable-source coverage. Exercise the real consumer
path; schemas, service health and Host counts alone do not prove this outcome.
A completed stop/send child pull request does not complete this root.

**Latest operator consolidation amendment, verbatim:**

> I want "live-sessions" deprecated, in favor of a bridge simply having an "active" status, that can be filtered `agent-bridge list --active --fleet --json`

> It's a bug if agent-bridge lists a session is active simply because an extension process got left dangling

This is part of the same inventory and lifecycle root, not a competing effort.
An active bridge must correspond to the Copilot process currently serving that
native conversation. A surviving extension process alone does not establish
activity. Keep hosting mode, durable identity and lifecycle evidence distinct.
The common list must support active filtering and declared-fleet discovery;
unknown and unreachable sources cannot become false empty results. Preserve
configured exclusions and use each venue's owning provider, including CDEs,
rather than assuming every declared venue is a plain SSH alias.

The precise inactive-reason schema and compatibility representation are
implementation proposals to reconcile with the existing contract, not additional
operator wording. Deprecate the legacy listing through a supported transition
that preserves compatible callers. The already released hosting correction's
owner-coordinated adoption remains separate and can continue under its existing
authority while this consolidation clears normal source review and CI.

**Latest delivery priority, operator wording:**

> Makesuretheagentfixingbridgeisabletogetitsworkthroughanddeployed.

Drive the complete delivery outcome rather than remaining in passive observation.
Prove that normal Main promotion contains the merged source, then coordinate
rollout through each retained host owner and its gates, and prove a real CLI/ACP
consumer exchange. An owner-held prerequisite requires its proof or an explicit
bounded operator exception; source merge or healthy status does not lift it.
Preserve review, required CI, original queued messages and all other holds.

**Corrected operator rule:**

> "resuming worktrees routes to the previous session in that worktree". Creating a new worktree should create a new session within it.

**Current ordered assignment:** first reproduce and fix queued Bridge messages
that are not submitted when the target becomes idle, using a real sender and
target to distinguish idle detection from submission failure. Then continue the
unified inventory slice with fleet-wide discovery across the five selected
hosts, including remote registrations, managed ACP conversations and standalone
hosts, with host-qualified routes. This priority amendment preserves the root
outcome rather than replacing it with one intermediate fix.

**Approved prerequisite scope:** the operator selected `both` in the
prerequisite-source chooser recorded below: resolve the Dispatch native
validation failure and release materialization failure through normal source
gates. This extends the source assignment for those prerequisites; it does not
replace the root outcome or lift the retained runtime and ownership holds.

The operator separately approved diagnosing and fixing the complete-source
archive-publication prerequisite through normal source review, tests and
release gates, including a reviewed bounded archive-contract revision if
needed. Preserve complete source content, existing owners and all retained
holds. This does not authorize a competing repair, CI bypass or local rollout.

**Stored-stop sequencing amendment:** the operator selected `reader-first`:
ship the stored-stop readers before enabling stop writes, then use a reviewed
rollback-support transition. The new writer stays disabled during reader
expansion. This is source sequencing, not proof of installed reader adoption
or authority for installation, service changes or queue replay.

**Latest source-defect disposition:** the original Core owner's evidence path
is unblocked by an explicitly scoped manual relay, not by successful Bridge
delivery. Reconcile and correct the reported source defects: admitted steering
must reach an idle SDK session; exact message inspection must expose its bounded
original body rather than only receipt metadata; and a qualified live address
must resolve its intended native conversation. Distinguish current-source
defects from older installed-peer gaps before changing code. Preserve the
original messages, native identities, source owners and resource holds.

- **Kind:** completion
- **Now:** Bridge `0.13.15-dev1` is live on the retained local host with the
  reviewed #15846 cross-machine contact fix and #15865 discovery guidance
  verified, reader-first stored-stop compatibility preserved (`reader=1`,
  `WRITE_VERSION=0`), and the native update queue empty
  ([2026-12-09 journal](journal/2026/12.09-reorganize-and-retained-host-adoption.md)).
  The fresh disposable CLI acceptance lane stopped at a native Worktrees launch
  timeout (`exit 3`, `session_reason: unregistered`, `session_id: null`, no
  Bridge 503/409); ACP was not attempted and the workspace checkout is retained
  for evidence. Next clean pathway (honoring Goal's Priority 1 ordering while
  working around owner-held remote adoption): (1) publish this reorganized
  effort and journal, (2) unblock Priority 1 queued idle-delivery live
  attribution and verify installed `0.13.15-dev1` non-launch surfaces while
  fixing the native launch/observation blockers, (3) finish Phase 3 `stop`/`end`
  selectors and exact local managed `stop`, (4) implement Phase 4 guarded
  creation and placement continuity, and (5) complete remaining fleet rollout
  and real CLI/ACP acceptance. Full chronological PR, promotion and earlier
  adoption history lives in [delivery-history.md](delivery-history.md).
- **Return:** finish the remaining selector, guarded lifecycle, qualification
  and release gates below, then return the driving worktree to its retained
  earlier objectives. Do not equate this source slice with receiving recovery.

**Acceptance:** every applicable Plan and Validation Plan item is resolved or
explicitly transferred to a named tracked objective; source changes are reviewed,
merged and verified in the normal release; the public docs and guidance describe
the new contract. The latest directive also requires owner-coordinated Bridge
rollout and the real inventory, resolution, read and safe-contact evidence above.
Do not treat source release as installed adoption.

- **Slug:** `unified-bridge-inventory-and-lifecycle`
- **Repo:** copilot-extensions
- **Branch(es):** the existing managed source worktree, with serial dependency-ordered PR slices
- **Created:** 2026-11-21
- **Status:** Active
- **Vision:** [Bridge inventory](../../../visions/plugins/agent-bridge/README.md#listing-defaults-to-registered-excludes-archived), [potential targets](../../../visions/plugins/agent-bridge/README.md#potential-target-discovery), [creation](../../../visions/plugins/agent-bridge/README.md#deliberate-creation-prefer-owned)
- **Umbrella issue:** #13811

## Guiding Intent

Make Bridge a legible conversation layer rather than a choice among
managed-session, interactive-registration and workspace catalogs. Discoverable
does not mean currently controllable. Preserve independent evidence for
assignment, process liveness, source completeness and delivery.

Reuse Worktrees' workspace/head/assignment facts, Driver hosting and Bridge's
existing registration, target, lifecycle and namespace owners. Do not construct
another authoritative registry or make listing trigger execution.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Normalization author | Owns reviewed intent, implementation, qualification and source PRs | #13811 and its managed source branches |
| Registration recovery author | Provided the merged registration and passive-catalog prerequisite | #13797 |
| Existing workspace, Driver and venue owners | Retain their allocation, hosting, policy and resource boundaries | Their existing source contracts and linked efforts |

## Coordination

- **Topology:** serial PRs in dependency order; retain the existing worktree's
  ownership and pull it forward after each merge.
- **Host (owns PRs):** Normalization author.
- **Delegates:** none assigned by this plan.
- **Handoff:** retain this canonical effort, exact current slice, review state
  and original limits; a source PR does not transfer deployment custody.
- Reuse merged #13797 rather than opening a replacement. Its registration
  and passive local catalog owners retain their boundaries; resolve actual
  content overlap through the original author.
- Preserve the separate freshness work in #11298 and namespace latency work in
  #5761. Unavailable observations do not authorize repairing their services.

## Context

Existing Bridge sources already compose managed sessions, the Host index,
interactive registrations and workspace discovery in a typed target inventory.
The public command surface still exposes different categories and selection
rules. A process can remain alive while its receiving extension fails and its
workspace discovery source is incomplete. A zero in one index is therefore not
a machine-wide process count or proof that no bridge exists.

The change extends the [Bridge vision](../../../visions/plugins/agent-bridge/README.md).
It follows [service-contract evolution](../../../docs/patterns/service-contract-evolution.md)
and the existing [session-hosting boundary](../../../visions/session-hosting/README.md).
The implementation must expand receiving owners before migrating consumers,
preserve supported legacy callers and rollback, and retire duplicate public
terminology through a declared transition rather than change an old JSON shape
silently.

## Request

The [public-safe inception](inception-transcript.md) retains the original
request, the explicit new/resume correction and the instruction to reconcile
the driving worktree's charter. Its one example project name is generalized.
The current contract is the approved proposal with that correction applied.
The later consolidation amendment and its active-process correctness rule are
preserved verbatim in Goal. They extend this same root to the common
`list --active --fleet --json` surface and deprecation of the separate listing;
they do not authorize a new competing implementation or unrelated runtime repair.


## Scope Approvals

Full verbatim operator questions, chooser responses and historical one-time PR
approvals are preserved without modification in
[scope-approvals.md](scope-approvals.md). Active standing bounds for this root:

| Scope | Current standing authority & bounds |
|-------|-------------------------------------|
| **Bridge source & delivery** | Assigned Bridge source fixes, relevant tests, understood rebases, normal PR review, required CI, merge and Main release; no CI bypass. On 2026-12-09 the operator explicitly authorized filing and fixing bugs that stand in the way toward the root goal through normal source/review/CI gates (preserving all runtime/installer/custody holds). |
| **Owned PR attribution repair** | Class-level approval (`effort`) to preserve backup refs and normalize identical-tree commit identity/trailers on owned Bridge PRs before normal publication. |
| **Stored-stop sequencing** | `reader-first`: readers shipped (`#14767`, `reader=1`); production stop writes stay disabled (`WRITE_VERSION=0`) until a reviewed rollback-support transition clears. |
| **Owner-coordinated Bridge rollout** | Coordinate authorized Bridge rollout through the retained installer and per-host owners after Main release (explicitly covers retries after fixes until fleet proof completes); never transfer installer custody, enroll receivers or force-restart services/agents. |
| **Dedicated CLI/ACP validation** | `dedicated-validation`: disposable CLI/ACP conversations and managed workspaces through retained owners (`create/list/send/read/stop/resume/end`, retries after reviewed fixes, cleanup of newly created validation resources only); **30 minutes/run**, **at most 1 running conversation per hosting mode**. |
| **Unchanged holds** | Protect original conversations, Bootstrap retirement custody, failed native-start evidence/keys (no replay/reclamation; Core owner restored), remote host exclusions/resident-policy gates, credentials/TLS and required review/CI gates. |

## Plan

Completed PR, promotion SHA and qualification records are archived in
[delivery-history.md](delivery-history.md) and the dated journal entries.
Remaining work follows four dependency-ordered tracks (preserving Goal's
Priority 1 idle-delivery precedence, with independent source tracks advancing
where remote receiver adoption is owner-held):
**Track A (Priority 1 idle-delivery attribution, non-launch `0.13.15-dev1`
verification & launch/observation blocker fixes) →
Track B (Phase 3 remaining `stop`/`end` selectors & exact local managed stop) →
Track C (Phase 4 guarded creation & continuity) →
Track D (Phase 5 fleet rollout, real CLI/ACP acceptance & closeout).**

### Phase 1 - Review the contract and capture the inception

- [x] Claim #13811 and identify #13797 as an independent prerequisite and owner.
- [x] Reconcile the driving worktree's charter and earlier unfinished objectives.
- [x] Publish and merge this effort and the revised Bridge vision before implementation.
- [x] Inventory affected CLI/API consumers and declare the supported transition
  ([conversation contract](../../../plugins/agent-bridge/docs/target-inventory.md#conversation-inventory)).

### Priority 1 - Attribute and fix queued idle delivery

- [x] Reconcile current Bridge source and queue/extension owners before reproduction.
- [x] Reconcile observed idle steering failure with current receiver source
  (#13862, #13883, #14038 released from `0.9.518-dev1`; installed adoption on
  older `0.9.503` receiver remains open — [record](journal/2026/12.02-idle-steering-reconcile.md)).
- [ ] Capture original enqueue, idle transition, submission and consumption
  evidence separately; identify which side fails without replaying unknown effects.
- [ ] Fix any remaining Bridge-owned failure with focused regression tests and
  normal review, CI and merge gates, without editing Driver core (accounting for
  #13862/#13883 without assuming every queued-input stall is resolved).
- [ ] Repeat the real consumer flow through an authorized validation lane and
  record any installed-adoption boundary separately from source completion.

### Phase 2 - Prove one truthful bridge inventory (source complete; fleet acceptance in Phase 5)

- [x] Consolidate ordinary discovery on `list --active --fleet --json`, deprecate
  `live-sessions` behind a compatible alias, derive active status from the
  serving Copilot process, and expand declared-fleet discovery including CDEs
  (#14034, #15183, Main `854a591346ae` / `0.9.605-dev1`).
- [x] Implement canonical bridge projection, scoped filters, independent source
  completeness/freshness/liveness/control evidence, five-host fleet composition
  and mixed isolated CLI fixture qualification (#14034, #15183).
- [x] Reconcile mixed fleet observations with differing worktree evidence
  (#15783, Main `90615471256e`).
- [x] Qualify, release and validate cold-cache identity join and exposed-project
  degraded-identity retention (#15016 `0.9.590-dev1`, #15031 `0.9.591-dev2`).

### Phase 3 - Align selectors, lifecycle `stop`/`end` and separate potential targets

**Completed source slices (details in [delivery-history.md](delivery-history.md)):**

- [x] Common exact identity selector, `show`, local `read`/`wait`/`send`, remote
  native-result / keyed-prompt / registered-inbox providers and plain
  `send`/`read`/`wait` defaults (#14206 through #14572, Main `0.9.569-dev1`).
- [x] Identity-pinned workspace `resume` provider, opt-in caller and ordinary
  resume defaults (#14705, #14719, #14739, Main `0.9.578-dev1`).
- [x] Reader-first stored exact-stop support with production writers disabled
  (#14767, Main `d2040f8cfee8` / `0.9.588-dev1`).
- [x] Remove unrelated read vetoes from exact remote ACP and qualified peer
  sends (#15846, Main `4c823cca9c6f` / `0.13.7-dev1`; deployed on local host in `0.13.15-dev1`).

**Open Phase 3 source and installed-qualification items (in execution order):**

- [ ] Qualify and release the provider-first exact local managed stop operation
  after the reviewed rollback-support transition (bind persisted, in-memory and
  live-client native identities under the lifecycle owner; preserve workspace,
  history, pending prompts, background-work refusal and unknown teardown outcomes).
- [ ] Route the remaining ordinary `stop` and `end` selectors (alongside already
  released `send`/`read`/`wait`/`resume`) through the common bridge identity with
  equivalent ACP and Mux semantics, negotiating daemon capability and preserving
  prior-peer refusal.
- [ ] Qualify bounded original-message body inspection for an exact message ID
  across remaining installed paths (source #15241 released in `0.9.612-dev1`;
  local CLI prefix read verified — [record](journal/2026/12.08-cross-machine-contact.md#installed-observations)).
- [ ] Reconcile the failed qualified live-address return across installed
  consumers and decide whether to read the owner source at start (source #15260
  reports 503 `owner_source_unavailable`, released in `0.9.613-dev1`).
- [ ] Complete installed qualification of legacy live handles, automatic peer
  return, scoped observation and retained-native hosting (source #15048, #15092
  and #15135 released; local scoped read/reply passed; cross-host, qualified-return
  and actual ACP contact remain open).
- [ ] Complete potential-placement coverage and installed adoption separating
  empty worktrees, eligible roots, containers, CodeSpaces, configured ACP hosts
  and external endpoints from bridges (additive passive source #15060 released
  in `0.9.593-dev1`).
- [ ] Verify installed adoption of dormant anchor exclusion and opt-in
  `list --archived` lookup (source #15446 released in Main `d2e048dce3e6`).
- [ ] Verify the installed consumer path for updated CLI help, skill guidance
  and target-inventory discovery docs (source #15865 released in Main
  `be67982b6a0c` / `0.13.14-dev1`).

### Phase 4 - Prove guarded creation and continuity

- [ ] Make new-worktree creation start a new session and existing-worktree
  resume select its prior session, honoring an authoritative legacy handoff.
- [ ] Enforce atomic active/last-assigned placement admission through the
  existing lifecycle owner; require explicit `end` before another creation.
- [ ] Preserve assignment on `stop`, disconnect, process loss and daemon restart;
  preserve conversation history when explicit `end` releases assignment.
- [ ] Default anchor-root creation to managed worktree allocation; require
  explicit anchor and scoped break-glass for direct or additional anchor use.
- [ ] Qualify the full `new`/`list`/`send`/`read`/`stop`/`resume`/`end` flow in
  isolated consumers without touching retained operator conversations.

### Phase 5 - Release, coordinate rollout and close the root

**Completed prerequisites:**

- [x] Dispatch native-validation prerequisite (#14329) and native HTTP telemetry
  fixture per-test budget requalification (retaining all 49 durable requests).
- [x] Multi-package materialization (#14339, #14349) and complete-source archive
  publication (#14421, #14437) prerequisites verified in normal Main promotion.

**Open delivery, rollout, acceptance and closeout items:**

- [ ] Run required targeted and cross-boundary checks, with explicit evidence
  and reasons for any unavailable validation tier.
- [ ] Complete documentation-impact review, changefiles and supported-contract
  migration notes, and drive all owned PRs through required review and CI.
- [ ] Verify actual release source and required packaged consumer closures.
- [ ] Reconcile the current inventory, resolver and lifecycle source and existing
  pull-request custody against the complete root, preserving independent owners.
- [ ] Coordinate authorized Bridge rollout with the retained installer and
  per-host owners after Main release; retain explicit unavailable coverage and
  do not overlap an owner's ongoing host repair.
- [ ] Prove real CLI and ACP inventory, durable-identity deduplication, handle
  resolution, supported reads and safe contact after rollout, including
  interrupted/resumed sessions and truthful native delivery/receipt states.
- [ ] Reconcile all Plan and Validation Plan items, publish the Done/archive
  disposition and finalize only this effort's eligible source worktrees.
- [ ] Return the driving worktree to its explicitly retained earlier objectives;
  do not infer their completion from this source delivery.

## Validation Plan

**Verified in source / bounded local controls:**

- [x] Realistic source/process fixtures show no active phantom after a Copilot
  process changes native sessions while its extension survives; non-active or
  unknown evidence stays truthful.
- [x] The deprecated `live-sessions` alias and existing list/inspection consumers
  retain documented compatibility during the reviewed transition.
- [x] A real local sender and target prove queue admission, idle observation,
  exact submission and model-facing consumption without fresh-key replay
  ([record](journal/2026/11.29-passive-scoped-inventory.md#bounded-local-idle-delivery-consumer);
  does not prove older receivers or remote exchange).
- [x] All five configured hosts contribute independent sources or an explicit
  source failure; remote routes name the owning host without masquerading as
  local handles (full rollout and live fleet acceptance remain below).
- [x] Listing and inspection allocate no workspace, start/resume no conversation,
  enroll no receiver and perform no per-row transcript scan or service recovery.
- [x] Current/prior CLI and provider fixtures preserve syntax, JSON meaning,
  effects, capability refusal and documented rollback behavior.
- [x] Five ordinary-inbox alias/retirement expectations reconciled under
  retained-input semantics (#15241; 295 tests passing at `b4aff8aaf8`).
- [x] Focused unit/Node tests, Python lint/typing, install-contract and required
  source CI pass for published slices (#15183, #15846, #15865).

**Remaining open validation gates (12):**

- [ ] Exact admitted-message inspection returns the original bounded body and
  truthful receipt state without side effects across installed consumers
  (source #15241 verified; local CLI prefix read verified).
- [ ] The actual `list --active --fleet --json` parser/process/API flow joins
  CLI, ACP and venue-backed conversations without duplicates, preserves
  exclusions and reports CDE/provider failures and malformed rows explicitly.
- [ ] Mixed owner evidence produces one bridge per workspace conversation,
  including running headed hosts with missing registration, dormant worktrees,
  live anchors, independent ACP/HTTP/WebSocket endpoints and unavailable sources.
- [ ] Sessionless workspaces appear only as targets; dormant anchors and
  archived history require explicit lookup; missing paths remain honest.
- [ ] Explicit project and repository entry points agree with CWD scope;
  machine/namespace/status/live filters preserve evidence and disambiguation.
- [ ] New worktree gets a new session; resume reaches the original session;
  pending legacy handoff never resurrects its predecessor.
- [ ] Concurrent create, active assignment, last assignment, unknown launch and
  daemon restart cannot admit a second bridge or lose original effects.
- [ ] `stop` preserves assignment; explicit `end` releases it without deleting
  history; unrelated owners and original message IDs remain intact.
- [ ] Anchor allocation and both break-glass exceptions enforce repository
  eligibility and current custody before effects.
- [ ] Real parser/process/API consumers and practical fresh-state/clean-room
  controls pass; record any unavailable live external lane without claiming it.
- [ ] Reviewed source is merged and released; no unapproved local rollout or
  earlier receiving acceptance is reported as complete.
- [ ] The authorized, owner-coordinated Bridge rollout and real consumer path
  satisfy Root acceptance; zero Host count never substitutes for the CLI
  registration census, and unreachable sources never become false empty results.

## Proposal

Use the existing target projection and owner adapters as the starting point.
Keep the bridge inventory, potential placements and retained archive distinct.
The public vocabulary converges on bridges; internal session storage need not
be renamed solely for presentation. Compatibility adapters are transitional,
not another permanent public discovery path.

## Journal

Dated pages retain every original journal entry. Linked canonical sub-docs:
[scope-approvals.md](scope-approvals.md) (verbatim approval history) and
[delivery-history.md](delivery-history.md) (PR/promotion archive through 2026-12-08).

- [2026-12-09](journal/2026/12.09-reorganize-and-retained-host-adoption.md) - Retained-host `0.13.15-dev1` adoption, native CLI launch timeout and effort/agenda reorganization.
- [2026-12-08](journal/2026/12.08-cross-machine-contact.md) - Fleet inventory release and cross-machine contact correction.
- [2026-12-07](journal/2026/12.07-bridge-footprint-guard.md) - Bridge footprint trim on Main, footprint guard merged, measured update pending.
- [2026-12-06](journal/2026/12.06-bridge-0.11.19-rollout.md) - Bridge 0.11.19 rollout, freshness blocker and payload-trim direction.
- [2026-12-05](journal/2026/12.05-archive-lookup-merge.md) - Explicit archived-conversation lookup review corrections and merge.
- [2026-12-02](journal/2026/12.02-idle-steering-reconcile.md) - Idle steering failure reconciled with current receiver source; installed adoption qualified.
- [2026-12-02](journal/2026/12.02-qualified-address-owner-source.md) - Qualified live-address return, unread owner-source correction and merge.
- [2026-12-01](journal/2026/12.01-message-inspection.md) - Bounded original-message inspection, retained source corrections, merge and release.
- [2026-11-30](journal/2026/11.30-acp-hosting-and-admission.md) - Failed dedicated ACP run, deadline disposition and retained-hosting/admission correction.
- [2026-11-30](journal/2026/11.30-registry-read-stall.md) - Registry-read stall correction, source merge and pending owner-led revalidation.
- [2026-11-29](journal/2026/11.29-passive-scoped-inventory.md) - Passive cold-cache counterexample and exact native identity correction.
- [2026-11-26](journal/2026/11.26-identity-pinned-resume.md) - Exact-resume merge, qualification and source-release return.
- [2026-11-26](journal/2026/11.26-exact-managed-stop.md) - Exact managed-stop qualification and unknown teardown boundaries.
- [2026-11-25](journal/2026/11.25-default-selection-review.md) - Default-selector review corrections and consumer qualification.
- [2026-11-24](journal/2026/11.24-remote-results-and-validation.md) - Result bounds, delivery and validation.
- [2026-11-23](journal/2026/11.23-exact-observations-and-sends.md) - Exact inspection, observations and sends.
- [2026-11-22](journal/2026/11.22-inventory-and-selectors.md) - Fleet inventory and selectors.
- [2026-11-21](journal/2026/11.21-inception.md) - Initial scope and coordination.
