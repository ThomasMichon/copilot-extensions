# agent-index standalone service

- **Slug:** `agent-index-standalone-service`
- **Repo:** copilot-extensions
- **Branch(es):** independent per-slice PRs against `dev`
- **Created:** 2026-10-08
- **Status:** Active
- **Vision:** [agent-index](../../../../visions/plugins/agent-index/README.md):
  `lightweight-client-and-declared-host-service`,
  `independently-packaged-indexer-service`,
  `released-version-controller-contract`, `deployment-backend-parity`
- **Umbrella issue:** #5768
- **Sub-issues:** #5769 (existing host recovery); #6383 (fleet service integration)

## Guiding Intent

Give the hosted indexer its own portable service-package and lifecycle boundary,
without making a Copilot plugin or a particular container controller the service
owner. Preserve lightweight clients, native host deployment, the durable
embedding engine, corpus state and task sequencing.

Phase 1 established the reviewed proposal and repaired the existing native host.
Implementation now proceeds in incremental reviewed slices, preserving the
native instance as a health-gated canary. No slice authorizes an unreviewed live
deployment or destructive migration of durable data.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Coordinator | Integration, implementation and canary rollout | Managed upstream worktree |
| Service implementer | Bounded independently packaged service slices | Exclusive package edit scope; Coordinator owns git and publication |

## Coordination

The finite #4194 intake below stays within the existing Phase 3/3a query
boundary. The Coordinator and current index, source, serving, Gateway and
corpus custodians retain their scopes. This assigns no new owner and grants
no credential, policy, store, query or deployment operation. Direct planned
receiving is separate from implementation, current receiving readback and
source disposition; existing live-Gateway and rollout gates stay independent.

The proposed #4220/#5302 families retain existing Index source/data,
serving-worker, migration, corpus/model/engine/canary and native/deployment
custodians. #6383 fleet source-credential/index-client, #5789 Gateway,
#6030 deployment and #6236 integration duties stay independent.
Existing-store repair remains later work, NOT a prerequisite for fresh
source-aware creation; neither mandatory Dispatch hosting nor another
controller is introduced. No store, worker, lock, process, reindex or
resource operation follows. Before any separate administrative source
judgment, require normal review and actual complete direct Plan/local AND
actual global Validation/Coordination/Journal delivery, permitted whole-current
readback and each literal source/hold/complete-transfer condition. Unknown
fit or custody retains the source; no generic ACK, expiry or reassignment.

The proposed #2295 six-clause current-mode declaration family below uses the
existing Phase 2/3 service/release/controller boundaries. Keep #2295 OPEN until
the incumbent #5768 custodian accepts its exact current-mode mapping, as the
source already requires. Ordinary automated document review does not itself
supply that acceptance. Preserve native/standalone, managed/controller, durable
engine, canary and optional-fleet custody; this is neither a universal ACK
condition nor an implementation appointment.

- **Topology:** independent per-slice PRs.
- **Host (owns PRs):** Coordinator.
- **Delegates:** bounded packaging evidence and implementation with exclusive
  file ownership; no delegated git, fleet enrollment or production changes.
- **Fleet integration:** #6383 owns the index service image, source-credential
  consumption and index-client adapter. #5789 owns Gateway routing/auth,
  #6030 owns fleet deployment/client lifecycle, and #6236 owns integrated
  coordination. Interface agreement precedes changes to their surfaces; no
  competing Gateway, token broker or deployment controller is introduced.
- **Handoff:** this README and [architecture proposal](architecture.md) are the
  canonical portable plan. Deployment-specific elaboration remains downstream;
  the public plan never links to private state.

<!-- backlog-reconciliation:7556:transport-bridge-receiving -->

### Continuing source-specific Transport/Bridge custody

#### Source #1843

#1843 remains the assigned Index lifecycle/scoped-activation
coordination token pending its existing owner's complete accepted
disposition. Native, lightweight-client, managed-companion and standalone/
controller modes retain explicit mode-qualified authority and safe scoped
withdrawal; shared infrastructure is not stopped when one scope is disabled.
#1941's separate assigned effective-configuration boundary and generic
companion/engine/deployment owners remain independent. No full unconditional
same-owner completion receipt is inferred from this service plan.



#### Source #1941

#1941 remains the assigned effective-configuration token. Preserve
supported repository/knowledge/scoped overlays, current layered-resolution
credit and invalid-layer refusal. Its actual same-owner completion/
disposition caveat remains; no formal new signature ceremony or assignment
release is introduced. Generic companion supervision, runtime provisioning,
engine lifecycle and mesh deployment remain outside this finite slice.

#### Source #5616

The proposed finite knowledge-overlay intake below retains the existing
effective-configuration, lightweight-client overlay and transport custodians.
The assigned-token and same-owner disposition condition above remains specific
to #1941; it is neither removed there nor imposed as a universal #5616 ACK.
Engine, serving, corpus, migration, installer and operational custody remain
separate. Documentary receiving and any separate administrative judgment do
not require setup, corpus or route work, restart, native execution, updater
repair, rollback qualification or completion of this parent effort.
Review, actual merged receiving and current whole-source/receiver and
claims/custody readback remain distinct from implementing a selected remedy.



#### Source #2860

Existing adopter/harness validation, feed inputs/authentication,
SSH, GPU/model, data/canary/warm-engine and deployment owners retain their
actual source/resource authority. Missing authorized endpoints/query specs
remain a feed prerequisite, not a new whole-parent or generic ACK gate.
The four original witnesses remain separate. This plan neither runs them
nor transfers private deployment responsibility to its documentation author.

## Context

- The independently installable `agent-index-engine` is the embedding RPC
  program, not the complete hosted indexer. The HTTP/query surface, queue,
  source ingestion and detached workers still live in the plugin's base package.
- Reuse the existing durable-engine and server-package-split work rather than
  recreating their model/runtime boundary.
- `worktree-manager` supplies the standalone version-slot installer precedent.
  Existing versioned-runtime and zdd contracts supply candidate completeness,
  activation and active/passive service cutover.
- The existing native host has two recovery defects tracked in #5769:
  installer activation ignores effective configuration layers, and a detached
  successor can remain inside a Windows management Job.
- The architecture proposal is future design, not a description of a service
  distribution already shipped.

## Request

Operator request, with deployment-specific names redacted; the portable intent
and qualifications are preserved:

> Help fix the routing for the index service locally first. We want to make sure
> it self-heals. We'll want to start an effort to get agent-index's indexing
> service build out in the [operator's container platform] container.
>
> I think the correct approach will be to define agent-indexer's indexer service
> as its own service package, not a plugin, and install and update it the same way
> as worktree-manager (though with a container spec). The [deployment controller]
> device will need to check upstream periodically for `main` releases, and then
> pull down and deploy the updated service version.
>
> Ideally, we'll maintain back-compat with the lightweight non-container install
> if possible.
>
> Help build out a vision and architecture plan stream in copilot-extensions.
> Ideally what's upstream is agnostic to the factory-specifics for now, any
> mostly just defines the standalone service, with its version-slot installer
> and config support, and (maybe) a generic dockerfile.

Subsequent operator decision: do **not** enable the optional Windows Scheduled
Task tier for the current host. The recovery repair and proposal must not
silently introduce that tier.

Subsequent operator request:

> Great. Continue driving. Make sure our instance stays healthy as we upgrade it
> as a guinea pig during this work

Architecture clarification, verbatim:

> I mean, arguably the system decomposes into four pieces:
> 1. API surface and master controller
> 2. Indexing/embedding engine
> 3. Actual DB
> 4. Client wrapper
> 1-3 could run in independent containers if needed. We should break it down in a
> reasonable manner.

After the merge-only pause, the operator authorized resumption:

> Okay, we may resume work now

Subsequent operator direction, with only the private target name redacted:

> Okay, great. Next step is to contribute to the fleet-manager effort and focus
> on getting agent-index's indexer service to run in a container on [the selected
> Linux fleet host], with token requests routed through the Gateway to a
> subscribed controller, and provide the transport so that agent-index client
> CLI calls can reach the Gateway to make queries, served by the container.

The portable integration is specified in [fleet integration](fleet-integration.md).
The concrete host, capacity and enrollment configuration stay downstream.
This direction prioritizes the container integration slice; it does not mark
unfinished native activation, rollback or platform-parity gates complete.

Operator clarified the Gateway target:

> Contribute to the new fleet-manager Gateway; leave the older Gateway untouched

Subsequent completion direction, with the private host substrate generalized:

> Is this running yet in a container? If not, set your goal to be having this be
> running in the [selected Linux environment] container, deployed via Komodo,
> accessed via the Gateway, with the same indexed sources and equivalent chunks.

This is actual managed serving and corpus parity, not a synthetic image proof.
The authorized-store proposal below is an **agent-recommended** response to a
measured serving blocker. It does not authorize modifying an incumbent store or
premature Gateway retirement; concrete adoption and prototype reconciliation
remain downstream.

Later priority clarification, public-safe summary: the operator selected
`fresh-isolated-reindex` and directed that the independently deployed indexer
must index on its own. Existing data transfer and migration are explicitly later
work. The first adoption uses fresh isolated state and authoritative source
ingestion, not an incumbent database copy. This does not waive new-writer
ownership, source authorization, persistence or the existing advanced upgrade
and rollback gates; legacy backfill is not a blocker for cold creation.

## Plan

### Phase 1 - Existing recovery and reviewed proposal
- [x] Restore the existing host using its durable launcher; verify live routing
  and preserve the warm engine and queue.
- [x] Fix effective-config activation parity and management-Job survival (#5769);
  source regressions and isolated real-process checks pass; deployed in `0.10.10-dev1`.
- [x] Revise the vision and review the [architecture proposal](architecture.md).
- [x] Land the proposal/recovery PR, observe release promotion and deploy the repair.
- [x] Record which recovery is event-driven and which requires a continuously
  running lifecycle authority; do not claim unattended restart from logon
  registration alone. _(agent-recommended validation clarification)_

### Phase 2 - Independent service distribution
- [ ] Align component contracts with the API/controller, execution, persistence
  and client decomposition before moving or distributing code.
- [x] Define the service package, executable and portable release descriptor
  outside the plugin marketplace. The normal package/executable landed in
  #5863; pinned bundle integrity/compatibility validation is implemented.
  Authenticated acquisition/build provenance remains a lifecycle gate.
- [x] Extract or compose the existing hosted query, indexing and worker code
  without rebuilding a parallel implementation (#5863, local adapters).
- [ ] Implement the version-slot installer and durable configuration/state
  contract, including health-gated activation and rollback.
- [ ] Preserve existing CLI, configuration and non-container host compatibility.
  Existing legacy macOS installs remain supported; the new candidate staging
  adapter initially admits Windows/Linux only. Equivalent owned-descendant
  supervision and first-touch staging must be proved on Darwin before claiming
  standalone macOS parity. _(agent-recommended staged platform admission)_
- [ ] Keep the live native canary healthy across reviewed upgrades; retain a
  validated previous slot, verify worker adoption and protect the warm engine.
- [ ] Define and test schema/queue rollback limits explicitly rather than assuming
  immutable executable slots make data rollback safe. _(agent-recommended)_

### Phase 3 - Deployment adapters and release reconciliation
- [x] Review the [fleet integration contract](fleet-integration.md) (#6385).
- [ ] Agree non-overlapping Gateway and subscribed-controller credential
  interfaces with the existing fleet campaign owners (#6383); independent image
  preparation consumes only the existing standalone host contract.
- [x] Package the standalone indexer for an independently configured Linux
  container, preserving one local corpus/task writer and ordinary native use
  (#6433). Fleet credential/engine artifact closure remains separate.
- [ ] Consume source/account-scoped, refreshable credentials requested through
  the Gateway from an authorized subscribed controller; keep ingestion
  credentials separate from query-caller authentication.
- [ ] Provide explicit index-client Gateway query transport backed by the
  container service; preserve typed results and report authorization/transport
  failures without falling back to a different trust domain.
- [ ] Supply the portable discover/install/activate/status/rollback contract for
  an external released-`main` reconciler; keep its deployment platform downstream.
- [x] Supply a generic image definition for the requested container deployment;
  keep model/cache/data and controller ownership explicit (#6433).
- [ ] Integrate standalone-service versioning and release validation without
  declaring a second Copilot plugin.
- [ ] Prove native-host and optional-container parity before any downstream
  placement/routing migration.
- [ ] Deliver the authorized Komodo-managed container deployment through the
  new Gateway with the same indexed sources and equivalent chunk coverage.
  The two-chunk synthetic proof does not satisfy this completion gate.

### Phase 3a - Authorized-store migration and serving eligibility

- [ ] **I4194-P1:** Enforce the existing trust-domain compatibility policy on
  ordinary NON-Gateway search as well as Gateway queries, including when
  optional source/repository filters are omitted. Missing or unreadable
  domain policy must fail closed OR return the supported explicit-unavailable
  result, never search all domains. Keep the separately authorized family
  route distinct; introduce no new authorization policy.
- [ ] **I4194-V1:** Exercise actual ordinary non-Gateway and Gateway query
  boundaries with optional filters omitted/present, policy-compatible and
  policy-incompatible domains, and missing/unreadable domain policy. Verify
  the existing policy's permitted behavior, no incompatible cross-domain
  results and no search-all fallback.

- [x] Review the [authorized-store migration](authorized-store-migration.md)
  contract (#6605).
- [x] Create source-aware fresh state, maintain new ingestion/deletion, and
  provide native scoped retrieval under #6383. Bounded legacy ID
  partitions are not eligible for full-corpus Gateway serving within its
  existing transport deadline. Implementation merged in #6650; inference-fixture
  measurements do not close the real-model/live serving gate.
  _(agent-recommended measured blocker closure)_
- [ ] Later: implement existing-store projection/backfill with verified legacy
  writer exclusion and #6240/#6030 lifecycle coordination. Do not mutate an
  incumbent store or treat this later capability as a cold-creation prerequisite.

**Immediate implementation priority:** create source-aware fresh state and
maintain canonical provenance during new ingestion/deletion, then prove
store-native scoped retrieval and autonomous indexing. Existing-store backfill,
legacy-writer exclusion and data transfer remain tracked for later realization;
unsupported existing layouts fail explicitly without mutation.

<!-- backlog-reconciliation:7556:transport-bridge-receiving -->

### Direct retained Transport/Bridge acceptance

**Agent-recommended additive tracking amendment.** Preserve every incumbent
Request, status, checked credit, original row and first unresolved gate. The
direct rows below retain unfinished work at its original finite scope,
alternatives and evidence tiers. They do not authorize implementation,
native/installed trials, operational changes, source closure, reassignment
or claim/resource release. Normal review, actual merge and complete current
receiving readback precede any separate source-specific disposition.


#### Source #1843

- [ ] **P1843-companion:** For the supported managed-companion mode,
  retain a generic plugin-owned companion declaration consumed by Dispatch,
  not hard-coded Index lifecycle logic. Reconcile a configured host and
  scope withdrawal through that mode's selected authority; native/self-
  supervised and standalone/controller modes keep their accepted owners.
  Cover absent configuration, external knowledge configuration, ordered
  host selection and lifecycle reconciliation at their original contract tier.


- [ ] **P.1843.effective-inertness:** Keep enabling/loading the plugin distinct from activation.
  Absent/invalid effective repo/bound-knowledge scope emits no product command capability,
  provision/start/routing or service mutation; preserve legitimate metadata-only stamping/passive
  inspection.

- [ ] **P.1843.mode-qualified-authority:** Use current ACCEPTED mode-qualified lifecycle:
  native/self-supervised host, supported managed-companion and standalone/controller modes each have
  an explicit existing lifecycle authority. Do NOT restore the obsolete rule that ALL Index hosts
  are exclusively provisioned/supervised by Dispatch.

- [ ] **P.1843.ordered-hosts-and-light-client:** Preserve canonical machine identity and ordered
  primary/failover SSH hosts with effective scoped configuration; clients do not install
  store/model/engine host dependencies. Gateway is an explicit separate mode, not a disguised SSH
  host.

- [ ] **P.1843.startup-no-service-work:** Session-start is metadata-only: no package provisioning,
  installation, service/engine start or hidden heavy host acquisition. Do not remove supported
  stamping or turn service's explicit host config into a required repo checkout.

- [ ] **P.1843.scope-safe-withdrawal:** Removing effective config/disabling the plugin withdraws
  ONLY its owning contribution/scope through the selected existing lifecycle owner. Preserve
  infrastructure, work, warm engine and other admitted scopes; no unreviewed
  stop/enrollment/resource or privilege action.

- [ ] **P.1843.retained-union:** Retain ALL original1843 requirements/acceptance AS MODIFIED by
  current accepted mode-qualified refinements, own assignment/coordination token, separate1941
  config gate and generic companion/engine/deployment source. Same-owner completion caveats stay
  exact, not a universal formal ACK; service Root does not silently absorb everything.

#### Source #1941

- [ ] **P.1941.supported-effective-layers:** Resolve client effective repo/required bound knowledge
  and CURRENT supported explicit scoped overlays through the existing authority. Preserve the
  accepted later layer semantics, not an obsolete literal path/fallback. Standalone service uses
  explicit host config, not plugin repo discovery.

- [ ] **P.1941.invalid-never-falls-through:** Missing/malformed/unsafe/ambiguous/unavailable
  REQUIRED config stays inactive or explicitly refused. Invalid higher-priority config NEVER
  silently falls through. No product capability/runtime/service action without opt-in;
  metadata/passive status exceptions retain their current supported semantics.

- [ ] **P.1941.every-entry-before-routing:** Gate EVERY actual client
  catalog/guidance/CLI/runtime-provision/routing first-touch boundary with the effective
  configuration decision, not just one boot/install path. Emit scope/capability only when valid
  opted in.

- [ ] **P.1941.no-startup-provision:** Startup/hook behavior remains metadata-only with no
  downloads/host service/engine start. Lightweight clients and ordered canonical SSH routes reach
  already-provisioned hosts.

- [ ] **P.1941.scope-and-assignment:** Generic Dispatch companion supervision, runtime/package
  provisioning, engine generation management and mesh deployment remain OUTSIDE1941.1843 and actual
  native/standalone/lifecycle owners retain those duties. Actual assigned config custodian remains;
  no same-owner unconditional completed receipt is invented or turned into a general ACK.

- [ ] **P.1941.retained-union:** Retain complete CURRENT1941 original and BOTH accepted refinements,
  all six scoped requirements/four acceptance rows, precedence/refusal/opt-in/CLI/SSH/metadata
  constraints, original assignment and separate release/installed/native tiers. Do not wait for
  unrelated whole-parent native or container/GPU gates.

#### Source #5616 - Transient knowledge-overlay resolution

- [ ] **I5616-P1:** Retain the correctly configured, knowledge-overlay-ONLY
  indexer-designation case for `search`, `similar`, `clusters` and `status`:
  a transient `state-root` timeout or invocation failure can become
  unavailable, silently omit the required configuration layer and surface
  misleading missing-setup advice. Preserve the reported legacy-path
  failure handling separately from the narrower same-cell truthful refusal;
  credit existing layered resolution, supported legacy behavior and that
  narrower refusal without claiming the entire chain is repaired. Select
  ONE OR MORE original remedies: bounded retry OR increased/configurable
  timeout OR a distinct truthful resolution error OR cause logging.
  Do not require all four. Preserve transient subprocess failures beyond
  the related Worktrees update race; repairing #4547 alone is insufficient.

##### Local Validation for #5616

- [ ] **I5616-LV:** Qualify the SELECTED remedy at its actual producer and
  client-consumer boundary for the knowledge-only designation case and the
  four named operations. Cover timeout/invocation failure and relevant
  nonzero-exit and malformed-resolution controls, contrasted with genuinely
  absent configuration. Check the behavior promised by the chosen remedy,
  including its bounds or diagnostic/cause evidence as applicable; do not
  silently require the unselected remedies or fixes to untouched branches.
  Preserve narrower truthful-refusal and supported legacy controls.
  Immediate-retry success and separately healthy route/engine observations
  remain observations, not proof of a new root cause, dead service, repaired
  corpus or completed migration.

#### Source #2860

- [ ] **P.2860.original-four-and-adopter-custody:** Retain FOUR separate original real
  consuming-environment witnesses: hosted feeds, second-machine SSH, actual CUDA/CPU fallback,
  durable corpus/config runtime cutover/compatible rollback. Existing harness/adopter validation,
  canary/warm-engine/data/model/deployment owners remain; packaging/coordinator authorship is not
  takeover.

- [ ] **P.2860.delivered-credit-not-native-proxy:** Credit closed96 build/CPU functional path,4345
  CPU engine lifecycle,6074 candidate staging, current native recovery and isolated
  image/query/restart proof ONLY at actual tiers. CPU-only~8.8k chunks/five tools or two-chunk
  synthetic image is not hosted feeds, GPU throughput or SSH witness.

- [ ] **P.2860.fresh-versus-existing-data:** Selected fresh-isolated creation/reindex does NOT need
  legacy backfill or incumbent database copy. The separate original2860 durable-corpus/config
  runtime cutover/compatible rollback witness still remains; preserve writer
  exclusion/data-compatible recovery, no stale-state restore or wider timeout as a proxy.

- [ ] **P.2860.retained-union:** Retain complete CURRENT2860 original and BOTH refinements, ALL four
  checklist clauses, real authorized inputs/venue/evidence tiers and explicit deployment-tail
  keeper/source/resource duties. No live feed, SSH, GPU, engine restart or cutover is granted; no
  everyhost or unconditional zero-outage veto.

- [ ] **P.2860.r0-check-8:** **Hosted work-tracking / PR feed — live good-citizen validation.**
  Exercise the optional hosted connector (work items + PRs) against a real managed tracker with
  operator-supplied query specs (e.g. "PRs assigned to me", one or two team backlogs) and confirm:
  incremental/delta by default, rate-limit-aware backoff, no-firehose guard holds, bounded
  footprint. Blocked on operator-supplied endpoints + query specs (auth via the host's existing
  credentialed CLI login).

- [ ] **P.2860.r0-check-9:** **SSH fan-in cross-host reach.** A second machine reaches the single
  service host's `agent-index` over an SSH port-forward (no per-machine listener, no new inbound
  port).

- [ ] **P.2860.r0-check-10:** **GPU-path exercise.** Run the CUDA embedding path on a GPU host (the
  Dev Box validator is CPU-only), confirming GPU throughput + CPU-fallback parity.

- [ ] **P.2860.r0-check-11:** **Durable index survives a runtime cutover** on the deployment host
  (index untouched by a versioned-runtime swap/rollback; not rebuilt on upgrade).

- [ ] **P.2860.r1-check-6:** Exercise authorized managed work-item/PR feeds with operator-supplied
  endpoints and query specifications, proving incremental/delta behavior, rate-limit/backoff
  response, no-firehose scope and bounded footprint. Source fixtures or connector presence do not
  supply those inputs or authorization.

- [ ] **P.2860.r1-check-7:** Prove a second machine reaches the selected service host over the
  intended SSH forward, without adding per-machine listeners or inbound ports. A newer Gateway route
  is not automatically that SSH witness.

- [ ] **P.2860.r1-check-8:** Exercise the actual CUDA/GPU embedding path and CPU-fallback parity
  with attributable host/runtime/model evidence; CPU-only engine lifecycle evidence is not GPU
  throughput qualification.

- [ ] **P.2860.r1-check-9:** Prove durable corpus/data/configuration survive an actual compatible
  runtime cutover and supported rollback without rebuilding the index; separate executable-slot
  selection from data/schema rollback.

### Proposed #2295 current-mode declaration and source authority

_(Agent-recommended tracking proposal; historical fixture retirement is credited,
not reversed. Review and source-specific incumbent acceptance remain separate.)_

- [ ] **P2295-1:** Identify every actually supported native/standalone and
  explicitly managed/controller declaration/profile producer and its
  authoritative selected service package, version and source identity.
  Distinguish lightweight plugin, service package, durable engine, immutable
  source generation and external-controller facts.
- [ ] **P2295-2:** Keep emitted/released version references synchronized with
  their owning runtime metadata through ordinary source changes, dependency
  bumps and release materialization, not repeated one-off fixture edits.
- [ ] **P2295-3:** Preserve declared source/provenance authority and exact released
  snapshot/artifact pinning. Detect stale, conflicting or missing declarations
  and receipt/digest/version mismatches; never silently substitute an ambient
  package or same-named sibling owner.
- [ ] **P2295-4:** Retain focused generation/release/controller regressions for
  declared version/source identity across updates and idempotent reconciliation.
  Source imports or a healthy empty service are not installed/serving convergence.
- [ ] **P2295-5:** Preserve mode boundaries: standalone/self-supervised operation
  gains no Dispatch service-owner dependency to satisfy an obsolete test.
  Managed placement remains explicitly selected and independently qualified;
  maintenance-task declarations are not service ownership.
- [ ] **P2295-6:** Retain native Windows/POSIX and supported controller/backend
  qualification under existing source/activation/readiness gates. An independent
  service version need not equal the lightweight plugin display version; no
  broader optional deployment is declared complete.

#### Local Validation for #2295

- [ ] **V2295-1:** Cover every actually supported native/standalone and explicitly
  managed/controller producer against authoritative selected package/version/
  source identity. Unsupported modes refuse; do not recreate the retired
  default Dispatch companion.
- [ ] **V2295-2:** Exercise ordinary source change, dependency bump and release
  materialization: emitted/released identity follows its owning metadata without
  one-off fixture edits or equalizing independent plugin/service versions.
- [ ] **V2295-3:** Cross exact snapshot/artifact identity with stale/conflicting/
  missing declarations and receipt/digest/version mismatches; refuse ambient or
  sibling substitution. Digest integrity is not authenticated acquisition or
  build provenance.
- [ ] **V2295-4:** Exercise focused generation/release/controller updates and
  idempotent reconciliation, pairing declarations with actual installed/serving
  identity at the originally applicable tier. Imports or healthy-empty-service
  fixtures alone cannot satisfy that convergence.
- [ ] **V2295-5:** Preserve native/standalone self-supervision without a Dispatch
  service-owner dependency, and independently qualified authority in explicitly
  selected managed/controller modes. Maintenance registration is not hosting.
- [ ] **V2295-6:** Retain original Windows/POSIX and supported backend/controller
  proof. Preserve legacy macOS compatibility versus candidate Windows/Linux
  staging limits and explicit Darwin qualification; no new every-host or
  whole-parent deployment gate is introduced.

### Proposed finite intake: source exclusion and historical vector repair

_(Agent-recommended documentary refinement; original operational work remains
with its existing owners and no execution is authorized here.)_

#### #4220 - Durable source-family ownership

- [ ] **I4220-P1:** Bind surviving worker AND replacement service to durable
  cross-process SOURCE ownership covering acquisition/discovery/ingestion/
  checkpoint THROUGH completed cursor publication AND source GC, not only
  individual store mutations or the former service's asyncio lock.
  Canonical overlapping families conflict even under different aliases;
  a pre-acquisition check alone cannot fence a later writer/GC.
- [ ] **I4220-P2:** Preserve exact ownership through cutover, adoption,
  completion AND crash recovery. Replacement defers/refuses while incumbent
  owns the source; generation change, missing reply or elapsed time is not
  release. No old-worker kill or forced adoption manufactures exclusion.
- [ ] **I4220-P3:** State participating new/legacy binary boundaries and
  owning safe drain/isolation/adoption alternatives. A new lock does not
  retroactively exclude an immutable old writer; do not mutate incumbent
  data or demand retrofitting every unsupported binary.
- [ ] **I4220-P4:** Preserve the deterministic A/B/C REVERT case: two aliases
  share a store but keep separate cursors; alias one completes B, alias two
  still has A, and C reverts a file changed only in B, so A..C can omit it
  although the store contains B. Require regression AND (shared COMPLETED
  watermark OR explicit stale-alias repair). Empty pending journal does
  not prove each cursor describes the shared store.
- [ ] **I4220-P5:** Credit participating source-aware kernel writer/FTS
  exclusion, fresh isolated queued synthetic ingestion and acquired-manifest
  journal admission, retaining those safeguards while extending the lock/
  cursor/GC domain. They are not mixed-generation/live-store proof or a
  replacement for the complete original. Keep independent canary/corpus/
  model/Gateway/rollback obligations and fresh-creation priority.
- [ ] **I4220-LV:** Exercise TWO owning processes on ONE synthetic source
  across cutover/adoption/completion/release AND crash recovery, canonical
  alias conflicts and writer/GC starting after acquisition. Prove A/B/C
  regression AND the watermark OR repair arm, safe legacy refusal/drain
  and no expiry/kill/takeover. Preserve actual source/fixture/native tiers;
  no universal native rollout or legacy migration prerequisite is added.

#### #5302 - Historical missing-vector repair

- [ ] **I5302-P1:** Keep historical no-vector DATA repair separate from the
  already-delivered fail-loud/embedding/checkpoint source fix. Original
  reported counts/percentage are dated motivation, not a current corpus
  health measurement, and current ordering cannot prove old data repaired.
- [ ] **I5302-P2:** Audit affected sources/tasks and verify `--full` actually
  re-embeds already-stored content against a KNOWN-CORRUPTED chunk before
  relying on it at scale. Preserve content-hash/resume-since semantics;
  generic full-run success is not that bounded original oracle.
- [ ] **I5302-P3:** Confirm the fixed-code worker is ACTUALLY SERVING BEFORE
  authorized backfill. Repair affected sources OR the full corpus and audit
  full-corpus coverage/vector presence against the original outcome.
  Source/release availability, healthy fresh state or contemporary counts
  alone do not supply historical repair evidence.
- [ ] **I5302-P4:** Give the proposed periodic/startup consistency check an
  explicit owning disposition: meaningful counts OR sampled per-chunk
  vector-presence monitoring as appropriate. Do not silently drop this
  original decision or require its implementation if rightfully declined.
- [ ] **I5302-LV:** Retain distinct evidence for affected-data audit,
  known-corrupted-chunk full-reindex behavior, fixed serving worker,
  affected-source/full-corpus repair and monitoring disposition. Existing
  operational/data owners control any later authorized work; no private
  corpus inspection, health probe, model/reindex/deletion/service action
  or cold-creation dependency is authorized by documentary intake.

## Validation Plan

- [ ] **I4194-G:** Verify query-time trust-domain compatibility on ordinary
  NON-Gateway search and the separately authorized Gateway/family route,
  including omitted optional filters and query-derived metadata. Missing or
  unreadable policy must fail closed OR return the supported explicit-
  unavailable result, never broaden to search all. Preserve existing
  source-specific and live-Gateway evidence tiers; planned receipt neither
  authorizes rollout nor requires implementation/native proof first.

- [x] Unit regressions for layered designation, unconfigured/client nonactivation
  and daemon detachment while retaining contained-test ownership.
- [x] A real management-process-exit check and stale-route recovery check, not
  just mocked spawn flags.
- [ ] Lightweight client install/import tests: no store, server or model stack
  acquired by ordinary read commands.
- [ ] First-touch native installation, interrupted/incomplete candidate rejection,
  configuration preservation and idempotent reconcile.
- [ ] Existing-client/new-service and new-client/existing-service compatibility,
  with explicit protocol/config schema expectations.
- [ ] Queued full/incremental sequencing, worker adoption and corpus preservation
  through update, failed activation and supported rollback.
- [x] Optional container restart, persistent volumes and graceful termination:
  isolated Linux candidate image, independent synthetic Git corpus and mock
  embedding RPC. Production model/credentials/Gateway integration remains open.
- [ ] Actual CLI -> authenticated Gateway -> container retrieval and distinct
  container -> Gateway -> subscribed-controller credential acquisition; prove
  refresh, expiry, controller disconnect and unauthorized/cross-source denial.
  Query admission and execution must bind each principal to its permitted
  corpus/source independently of fleet/service/operation authority, including
  omitted filters and query-derived metadata.
  Deterministic provider mocks supplement, never replace, live transport proof.
- [ ] Independently hosted API/controller, execution and persistence contracts,
  without cross-container database-handle or shared-SQLite assumptions.
- [ ] Authenticated inter-component transport and component/job/source-scoped
  authorization: reject unauthenticated, invalid-identity, cross-role and
  cross-scope operations without mutating queue or corpus state.
- [ ] Released snapshot/artifact pinning, digest/version verification, controller
  outage, repeated poll idempotence and concurrent-updater exclusion.
- [ ] Live target deployment belongs to a separately authorized downstream slice;
  no private venue provisioning in the portable proposal.
- [ ] Record incumbent and container source identities and per-source chunk
  coverage, then exercise actual CLI retrieval through the new Gateway.
  Explain any count differences; a healthy empty service or synthetic fixture
  is not corpus equivalence.
- [ ] Verify persistent deployment and restart through Komodo while retaining
  the incumbent as the rollback target until parity is demonstrated.
  _(agent-recommended migration safety gate; destructive retirement is separate)_
- [ ] Prove repeatable writer-owned source projection/migration and rollback
  compatibility, then measure actual authorized vector/FTS/hybrid requests
  against the existing Gateway deadline with real inference/transport headroom.
  Do not replace this gate with a larger timeout or a raised candidate cap.
  _(agent-recommended acceptance detail)_

<!-- backlog-reconciliation:7556:transport-bridge-receiving -->

### Global validation of retained Transport/Bridge acceptance

#### Source #1843

- [ ] **V1843-companion:** Qualify the actual plugin-declared
  managed-companion host and withdrawal path where that mode is selected,
  together with absent config, external knowledge and ordered SSH selection.
  Preserve native/self-supervised/controller authority and other admitted
  scopes rather than restoring universal Dispatch-exclusive hosting.


- [ ] **V.1843.effective-inertness:** Verify the COMPLETE original/refined clause at its ORIGINAL
  finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Keep enabling/loading the
  plugin distinct from activation. Absent/invalid effective repo/bound-knowledge scope emits no
  product command capability, provision/start/routing or service mutation; preserve legitimate
  metadata-only stamping/passive inspection.

- [ ] **V.1843.mode-qualified-authority:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Use current ACCEPTED
  mode-qualified lifecycle: native/self-supervised host, supported managed-companion and
  standalone/controller modes each have an explicit existing lifecycle authority. Do NOT restore the
  obsolete rule that ALL Index hosts are exclusively provisioned/supervised by Dispatch.

- [ ] **V.1843.ordered-hosts-and-light-client:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Preserve canonical
  machine identity and ordered primary/failover SSH hosts with effective scoped configuration;
  clients do not install store/model/engine host dependencies. Gateway is an explicit separate mode,
  not a disguised SSH host.

- [ ] **V.1843.startup-no-service-work:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Session-start is
  metadata-only: no package provisioning, installation, service/engine start or hidden heavy host
  acquisition. Do not remove supported stamping or turn service's explicit host config into a
  required repo checkout.

- [ ] **V.1843.scope-safe-withdrawal:** Verify the COMPLETE original/refined clause at its ORIGINAL
  finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Removing effective
  config/disabling the plugin withdraws ONLY its owning contribution/scope through the selected
  existing lifecycle owner. Preserve infrastructure, work, warm engine and other admitted scopes; no
  unreviewed stop/enrollment/resource or privilege action.

- [ ] **V.1843.retained-union:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Retain ALL original1843
  requirements/acceptance AS MODIFIED by current accepted mode-qualified refinements, own
  assignment/coordination token, separate1941 config gate and generic companion/engine/deployment
  source. Same-owner completion caveats stay exact, not a universal formal ACK; service Root does
  not silently absorb everything.

- [ ] **G1843:** Resolve every directly retained #1843 Plan and Validation clause at its original
  finite evidence tier, preserving alternatives, completed credit and existing custodians.
  Administrative tracking is not technical completion or claim release.

#### Source #1941

- [ ] **V1941-original:** Verify all four original outcomes:
  no effective config means no capability/mutation; valid bound-knowledge
  config enables lightweight SSH routing; invalid higher-precedence config
  never falls through; no startup path downloads dependencies or starts a
  service. Apply the current accepted layers, all six scoped requirements
  and every entry boundary, without absorbing provisioning/engine/deployment.


- [ ] **V.1941.supported-effective-layers:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Resolve client
  effective repo/required bound knowledge and CURRENT supported explicit scoped overlays through the
  existing authority. Preserve the accepted later layer semantics, not an obsolete literal
  path/fallback. Standalone service uses explicit host config, not plugin repo discovery.

- [ ] **V.1941.invalid-never-falls-through:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate:
  Missing/malformed/unsafe/ambiguous/unavailable REQUIRED config stays inactive or explicitly
  refused. Invalid higher-priority config NEVER silently falls through. No product
  capability/runtime/service action without opt-in; metadata/passive status exceptions retain their
  current supported semantics.

- [ ] **V.1941.every-entry-before-routing:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Gate EVERY actual
  client catalog/guidance/CLI/runtime-provision/routing first-touch boundary with the effective
  configuration decision, not just one boot/install path. Emit scope/capability only when valid
  opted in.

- [ ] **V.1941.no-startup-provision:** Verify the COMPLETE original/refined clause at its ORIGINAL
  finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Startup/hook behavior remains
  metadata-only with no downloads/host service/engine start. Lightweight clients and ordered
  canonical SSH routes reach already-provisioned hosts.

- [ ] **V.1941.scope-and-assignment:** Verify the COMPLETE original/refined clause at its ORIGINAL
  finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Generic Dispatch companion
  supervision, runtime/package provisioning, engine generation management and mesh deployment remain
  OUTSIDE1941.1843 and actual native/standalone/lifecycle owners retain those duties. Actual
  assigned config custodian remains; no same-owner unconditional completed receipt is invented or
  turned into a general ACK.

- [ ] **V.1941.retained-union:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Retain complete CURRENT1941
  original and BOTH accepted refinements, all six scoped requirements/four acceptance rows,
  precedence/refusal/opt-in/CLI/SSH/metadata constraints, original assignment and separate
  release/installed/native tiers. Do not wait for unrelated whole-parent native or container/GPU
  gates.

- [ ] **G1941:** Resolve every directly retained #1941 Plan and Validation clause at its original
  finite evidence tier, preserving alternatives, completed credit and existing custodians.
  Administrative tracking is not technical completion or claim release.

#### Source #5616

- [ ] **I5616-G:** Resolve the complete original/refined knowledge-overlay
  failure contract through I5616-P1 and I5616-LV at the SELECTED remedy's
  scope, preserving all four client operations, the one-or-more alternatives
  and existing partial credit. Complete planned receiving does not establish
  technical repair; conversely, running these controls or completing engine,
  updater, rollback, native, corpus, route or whole-parent work is not a
  prerequisite for documentary receiving or its separate administrative
  judgment. Preserve existing source/resource custody and #1941's own
  source-specific token condition without extending it into a generic ACK.

#### Source #2860

- [ ] **V.2860.original-four-and-adopter-custody:** Verify the COMPLETE original/refined clause at
  its ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed
  credit and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Retain FOUR
  separate original real consuming-environment witnesses: hosted feeds, second-machine SSH, actual
  CUDA/CPU fallback, durable corpus/config runtime cutover/compatible rollback. Existing
  harness/adopter validation, canary/warm-engine/data/model/deployment owners remain;
  packaging/coordinator authorship is not takeover.

- [ ] **V.2860.delivered-credit-not-native-proxy:** Verify the COMPLETE original/refined clause at
  its ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed
  credit and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Credit
  closed96 build/CPU functional path,4345 CPU engine lifecycle,6074 candidate staging, current
  native recovery and isolated image/query/restart proof ONLY at actual tiers. CPU-only~8.8k
  chunks/five tools or two-chunk synthetic image is not hosted feeds, GPU throughput or SSH witness.

- [ ] **V.2860.fresh-versus-existing-data:** Verify the COMPLETE original/refined clause at its
  ORIGINAL finite scope, alternatives, venue, metrics and evidence tier; preserve completed credit
  and SAME source/resource custodians, no new everyhost/whole-parent/ACK gate: Selected
  fresh-isolated creation/reindex does NOT need legacy backfill or incumbent database copy. The
  separate original2860 durable-corpus/config runtime cutover/compatible rollback witness still
  remains; preserve writer exclusion/data-compatible recovery, no stale-state restore or wider
  timeout as a proxy.

- [ ] **V.2860.retained-union:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Retain complete CURRENT2860
  original and BOTH refinements, ALL four checklist clauses, real authorized inputs/venue/evidence
  tiers and explicit deployment-tail keeper/source/resource duties. No live feed, SSH, GPU, engine
  restart or cutover is granted; no everyhost or unconditional zero-outage veto.

- [ ] **V.2860.r0-check-8:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: **Hosted work-tracking / PR
  feed — live good-citizen validation.** Exercise the optional hosted connector (work items + PRs)
  against a real managed tracker with operator-supplied query specs (e.g. "PRs assigned to me", one
  or two team backlogs) and confirm: incremental/delta by default, rate-limit-aware backoff,
  no-firehose guard holds, bounded footprint. Blocked on operator-supplied endpoints + query specs
  (auth via the host's existing credentialed CLI login).

- [ ] **V.2860.r0-check-9:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: **SSH fan-in cross-host
  reach.** A second machine reaches the single service host's `agent-index` over an SSH port-forward
  (no per-machine listener, no new inbound port).

- [ ] **V.2860.r0-check-10:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: **GPU-path exercise.** Run the
  CUDA embedding path on a GPU host (the Dev Box validator is CPU-only), confirming GPU throughput +
  CPU-fallback parity.

- [ ] **V.2860.r0-check-11:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: **Durable index survives a
  runtime cutover** on the deployment host (index untouched by a versioned-runtime swap/rollback;
  not rebuilt on upgrade).

- [ ] **V.2860.r1-check-6:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Exercise authorized managed
  work-item/PR feeds with operator-supplied endpoints and query specifications, proving
  incremental/delta behavior, rate-limit/backoff response, no-firehose scope and bounded footprint.
  Source fixtures or connector presence do not supply those inputs or authorization.

- [ ] **V.2860.r1-check-7:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Prove a second machine reaches
  the selected service host over the intended SSH forward, without adding per-machine listeners or
  inbound ports. A newer Gateway route is not automatically that SSH witness.

- [ ] **V.2860.r1-check-8:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Exercise the actual CUDA/GPU
  embedding path and CPU-fallback parity with attributable host/runtime/model evidence; CPU-only
  engine lifecycle evidence is not GPU throughput qualification.

- [ ] **V.2860.r1-check-9:** Verify the COMPLETE original/refined clause at its ORIGINAL finite
  scope, alternatives, venue, metrics and evidence tier; preserve completed credit and SAME
  source/resource custodians, no new everyhost/whole-parent/ACK gate: Prove durable
  corpus/data/configuration survive an actual compatible runtime cutover and supported rollback
  without rebuilding the index; separate executable-slot selection from data/schema rollback.

- [ ] **G2860:** Resolve every directly retained #2860 Plan and Validation clause at its original
  finite evidence tier, preserving alternatives, completed credit and existing custodians.
  Administrative tracking is not technical completion or claim release.

- [ ] **G2295:** Resolve all six direct #2295 Plan/local Validation pairs with
  their exact mode, version, provenance, update, serving and platform distinctions.
  Preserve the existing incumbent's exact current-mode acceptance condition and
  all independent source/activation/readiness gates. Historical #2858 fixture
  repair and #3187 companion retirement remain credited; #6047 integrity is not
  acquisition/build or deployment proof. Documentary review/intake cannot
  establish #2295's source disposition, reassign custody or complete this effort by itself.

- [ ] **I4220-G:** Resolve ALL I4220 Plan/local Validation and the whole
  original/refined durable source contract: acquisition THROUGH completed
  cursor AND GC, exact nonexpiring custody/crash adoption, canonical alias
  conflicts, A/B/C regression AND (completed watermark OR repair), and safe
  supported/legacy alternatives. Kernel/journal partials remain credited;
  documentary delivery is neither mixed-generation proof nor release.
- [ ] **I5302-G:** Resolve ALL I5302 Plan/local Validation independently of
  source repair and fresh creation: original affected-data audit,
  known-corrupted oracle, fixed SERVING worker BEFORE backfill, complete
  affected-source/full-corpus repair and explicit monitoring disposition.
  Retain operational/native/corpus custodians and original evidence scope;
  a documentary merge is not a repaired corpus or parent completion.

## Proposal

[Architecture proposal](architecture.md). It separates intended package
boundaries from implementation decisions and deployment-specific policy.

## Journal

### 2026-11-17 - Proposed transient knowledge-overlay intake

Proposed direct #5616 Plan, local Validation and actual global Validation
beside the existing effective-configuration boundary. The original
knowledge-only resolution/omission/misleading-setup chain and one-or-more
remedy choice remain intact; narrower truthful refusal and layered-resolution
credit are not whole-chain completion. Validation follows the selected remedy,
not all alternatives. Existing custodians and #1941's specific token condition
are unchanged. This proposal performs no implementation or operational work
and establishes no merged receipt, technical acceptance or source disposition.

### 2026-10-30 - Proposed source-lock and historical-repair intake

Whole eligible #4220/#5302 texts and complete fixed-pin ROOT research support
unchecked direct proposals. Participating kernel/journal and fail-loud source
work remain credited, not relabeled mixed-generation exclusion or repaired
historical data. Acquisition/cursor/GC, alias-revert and serving-before-backfill
conditions stay explicit. Historical data repair remains later, separately
owned work, not a fresh-creation prerequisite. No live corpus, lock, worker,
model or service was inspected or operated. Review, actual delivery,
complete current readback and separate source judgments remain outstanding.

### 2026-10-28 - Proposed six-clause current-mode declaration mapping

- Added direct #2295 Plan/local Validation pairs, actual global Validation and
  continuing custody under the existing service/release/controller owners.
  Historical fixture repair and affirmative companion retirement remain
  credited; no obsolete Dispatch-hosting mechanism is restored.
- The source's exact incumbent-custodian current-mode mapping acceptance is
  unestablished and remains separate from document review. No owner contact,
  declaration change, test, service operation, rollout or source disposition
  occurs here. Actual reviewed delivery/readback remains outstanding.

### 2026-10-14 - Container packaging merged; managed serving remains open

- #6433 merged as `094f274783dbd0884bb207f1044862ce842d0514` after exact-head
  Copilot approval, all review threads resolved and required CI passing.
- The relocated service's contained artifact/image portfolio passed 457 tests
  with four explicit skips, preserving existing process deadlines. Short
  contained fixture roots fixed Windows build-path exhaustion without relaxing
  metadata or provenance assertions.
- Earlier real Linux first-touch ingestion, restart and graceful-stop evidence
  remains the two-chunk inference-fixture proof, not the operator's corpus.
  No incumbent database was copied or deployment cutover performed.
- This closes packaging and generic image-definition items only. Normal release
  promotion, fleet/engine artifact closure, renewed source credentials, real
  model ingestion and actual managed Gateway serving remain open. The next
  stretch wires explicit worker-local credential refresh and dedicated remote
  source materialization before live deployment and parity measurement.

### 2026-10-14 - Cold indexing implementation merged, rollout still open
- #6650 squash-merged into `dev` at `2026-10-14T20:35:15Z`, commit
  `e7b1cfb82a191c4f4f34aff9c71b203a52643364`. Current-head owner-authored
  Comment had zero open findings and all check contexts were complete without
  failure. The parent #6383 remains open.
- Re-read Phase 3a/Validation Plan and advanced the clean source worktree onto
  current `dev`, retaining the reviewed tip in a backup. The initial generic
  sync aborted conflicts replaying already-squashed commits; explicit
  pull-forward dropped only the fully merged history, not new local work.
- Release promotion, image packaging, real model/credentials, authenticated
  Gateway transport, Komodo deployment and source/chunk parity remain open.
  No incumbent data migration or live activation follows from the source merge.

### 2026-10-13 - Fresh autonomous store implementation prepared
- Implemented explicit `source-aware-v1` cold initialization, canonical
  source/language/repository projections maintained by new ingestion, and native
  prefiltered vector/FTS/hybrid retrieval. Legacy/nonempty stores are rejected
  for this mode, not migrated; old immutable writers are not claimed excluded.
- Actual queued Git full/incremental ingestion, unchanged rerun, deletion and
  reopen exercise fresh state. Only inference is a fixture. The large synthetic
  store has 140,000 candidates across 18 families; final full-scope vector/FTS/
  hybrid requests measure approximately 0.32/0.15/0.43 seconds without setup or
  tracemalloc. Real model, credentials, Gateway and deployment evidence is open.
- Independent review found serving-read exclusion, FTS child lifetime, uncertain
  destructive membership and fusion-weight defects. All four were corrected and
  independently verified. A further FTS completion-versus-availability defect
  was corrected with explicit success/no-op/failure outcomes and empty-store
  preparation before queued ingestion.
- Coordinator independently reran the final contained installed selections:
  19 cold/process/failure cases, 33 native search/FTS/worker/cluster cases, and
  93 standalone config/CLI cases passed. Installation contracts pass. This is a
  code/test slice awaiting publication, not a deployed indexer or corpus parity.

### 2026-10-13 - Authorized-store migration intent reviewed
- #6605 squash-merged into `dev` at `2026-10-14T01:14:28Z`, commit
  `3a0099244aea17181139533342f5d81b08cb6aa4`. The owner-authored current-head
  Comment review had no Medium/High findings; its Low documentation-impact
  omission was corrected in the PR description and the thread resolved.
  All checks, including the live required `workflow-lockdown-guard`, passed.
- Re-read Phase 3a and its Validation Plan after advancing onto the merged
  default. Start the writer/store implementation next; contract review does not
  complete migration, serving eligibility, real-model transport or corpus parity.
- #6383 remains open. No incumbent store, native runtime, Gateway enrollment or
  deployment changed as a result of this proposal merge.
- Subsequent interface inspection found no cross-process fence for all legacy
  writers. The operator selected fresh isolated reindexing and explicitly
  deferred transfer/migration. Redirect the next implementation to autonomous
  fresh-store ingestion and serving rather than make legacy backfill a cold
  deployment prerequisite.

### 2026-10-12 - Package relocated: agent-index-service/ -> services/index/
- Driven from the sibling `agent-dispatch-standalone-container` effort as a
  cross-cutting migration under the new
  `docs/patterns/standalone-service-layout.md` convention
  (`agent-<topic>` reserved for plugins; standalone packages now live at
  `services/<topic>`). Distribution name (`agent-index-service`),
  console-script entry point, and Python package/module name
  (`agent_index_service`) are unchanged -- only the top-level directory
  moved.
- Two real bugs surfaced and fixed by the move (not merely cosmetic): a
  `parents[N]`-depth test fixture (`test_release_distribution.py`), and a
  `project.parent`-based canonical-source lookup in the package's own
  `setup.py` build hook (`_build_runtime_resource.py`) that only broke
  under a REAL wheel build, not unit tests alone. See the full account,
  every touched file, and the real end-to-end validation (`python
  tools/run-standalone-tests.py services/index --prepare --smoke` -- 371
  passed, 2 skipped) in the `agent-dispatch-standalone-container` effort's
  own Journal entry for this date.

### 2026-10-12 - Offline image candidate and clean first-touch proof
- Implemented verified offline context preparation and the generic non-root
  image contract. The normal installed-package suite passes 416 tests with three
  platform/opt-in skips; no source-path import override masks wheel behavior.
- Actual governed native acquisition exposed a 176 MB compiled store member
  exceeding the first-party 64 MiB budget. Added a bounded native-only 256 MiB
  member profile while retaining first-party limits, aggregate/metadata limits
  and full RECORD/hash checks; exact-boundary and aggregate regressions pass.
- Built the actual Linux image entirely offline after approved digest-pinned
  base and governed wheel acquisition. Same-source test wheels model the frozen
  development versions only; this is not a released or production artifact.
- A clean empty-volume repeat, without recovery or store seeding, enqueued a
  real full Git ingestion task and produced two chunks/two vectors. The existing
  client retrieved both fixture hits; restart retained the same completed task,
  corpus and vectors. Both direct container stops exited zero. Only model
  inference was mocked; package installation, API, queue, workers and persistence
  were real.
- Corrected proof-fixture task-status, runner-settlement and indexed-source-family
  expectations before the clean repeat. Removed the exact owned test container
  and state volume; retained the candidate image for publication follow-up.
- No native database copy, native engine restart, existing Gateway change or
  new-Gateway/token integration occurred. Publication and remaining fleet
  interfaces continue under #6383.
- Review corrections bind Dockerfile and ignore-file hashes to an independently
  pinned contract and add trusted pre-Docker bounded tar capture. The actual
  installed SDK built a new offline image from that snapshot; a tampered recipe
  was rejected before even resolving a builder. The corrected image passed
  another clean empty-volume ingestion/query/restart/exit-zero proof. Full
  installed validation now passes 446 tests with three platform/opt-in skips.
  Cleanup retains primary failures, hashed lock records are typed, and ARM
  manylinux admission matches its 2.17 minimum policy.

### 2026-10-12 - Fleet integration intent reviewed; image slice started
- #6385 squash-merged into `dev` at `2026-10-13T00:37:08Z`, commit
  `b688933b1df0c27c8327f39bfa4d3410dd8f86e8`, after current-head Copilot
  APPROVED and actual passing required PR gate. Fixed corpus/source query and
  status metadata authorization requirements; the stale index finding was
  already fixed and resolved with its exact anchor.
- Operator selected the new fleet-manager Gateway; existing adopter Gateways
  remain untouched. No runtime or data cutover follows from reviewed intent.
- Re-read the merged Plan. Started the independent container image/preparation
  slice using the existing standalone host contract. Gateway/credential
  interface agreement and real subscribed-controller routing remain open.
- Assigned exclusive package edits to the Service implementer; Coordinator owns
  integration, git, publication and live-venue validation. Image work does not
  modify fleet-owned resident routing, credentials or deployment authority.

### 2026-10-12 - Candidate staging merged; fleet integration prioritized
- Immutable native candidate staging #6074 merged into `dev` at
  `2026-10-12T13:13:08Z`, commit `2d4b613846a5bb70b6fd76bdc358ed22f0931835`.
  Candidate preparation is not active-slot selection, schema-safe rollback or
  deployed standalone service readiness; those gates remain open.
- Captured the operator's container/Gateway/subscribed-controller direction,
  redacting only the private host identity. Claimed #6383 after deduplication
  and requested coordination with the existing routing and fleet owners.
- Prepared the portable integration proposal before implementation. The current
  fleet release/receipt work and native identity contracts retain their owners.
  No live enrollment, container deployment, data migration or token grant was
  performed by this proposal.

### 2026-10-08 - Kickoff
- Operator confirmed the slug. Public coordination opened in #5768; the bounded
  current-runtime recovery defects are tracked in #5769.
- Existing packaging and vision evidence was reviewed. The embedding program
  already has an independent package; the hosted indexer does not yet.
- Operator declined Windows Scheduled Task supervision. No task registration
  is part of this effort's current repair.
- Recovery validation: 20 focused regression tests passed, followed by 221
  adjacent activation/configuration/installer/deploy tests (23 platform skips).
  The real layered resolver selects the same host role as the deployed CLI.
- Isolated Windows integration: a deployed successor remained healthy after its
  real kill-on-close management Job was closed. After terminating that owned
  test instance and retaining its stale routing advertisement, a second
  deployment replaced the route and survived another Job closure. Temporary
  data and both test processes were cleaned up.
- Validation tiers: unit and simple real-process integration exercised.
  Full installer clean-room and live external-venue execution are deferred to
  the standalone implementation slices; the current recovery was reproduced
  and checked on a Windows native host. No external deployment was provisioned.
- #5779 merged after an approving Copilot review and passing required CI.
  Review corrected the lifecycle note to reflect the active installer `ensure`
  hook and added explicit fail-closed resolver-error handling with a bounded
  diagnostic on both installer platforms. The contribution landed on `dev`;
  release promotion and local deployment remain part of Phase 1.
- The proposal is reviewed, not an implemented standalone distribution.
  Phases 2 and 3 remain future service-package and deployment-adapter slices;
  no downstream host-routing migration has started.
- Release #5794 merged on `main`. Its activation-helper content matched the
  validated source exactly; contribution-SHA ancestry was not used as proof.
  Unified update deployed agent-index `0.10.10-dev1` through a clean, non-forced
  active/passive cutover.
- Post-deployment: the successor served after the updater exited. Two actual
  installer `ensure` invocations selected the layered host configuration and
  preserved the healthy instance/route; configured CLI retrieval returned
  populated hits. The original indexing worker remained alive and adopted,
  and the warm embedding engine remained loaded at background priority.
- No Scheduled Tasks were added. Recovery through session-start `ensure`,
  explicit `ensure` and update is event-driven; continuous unattended crash
  supervision remains a separately selected lifecycle-authority contract.
- Phase 1 is complete. Remaining service distribution and container/controller
  implementation belongs to Phases 2 and 3, tracked by #5768, not to a claim
  that the reviewed proposal already shipped that implementation.

### 2026-10-08 - Four-piece implementation and native canary
- Operator authorized continued implementation and explicitly selected the
  current native instance as a canary.
- Operator refined the architecture to API/master controller, indexing/embedding
  execution, actual database and client wrapper. Independent containers for the
  first three are optional deployment choices, not a mandatory first migration.
- Implementation will reuse existing queue/query/store/engine behavior while
  making those boundaries explicit. The existing embedding package alone is
  not the hosted indexer, and a renamed embedding executable would not satisfy
  the requested split.
- Baseline native service and warm engine are healthy, active indexing remains
  adopted, and a complete previous native version slot is retained. A bounded
  development health check is active; it is not new permanent service supervision.
- Four-piece/authenticated-boundary amendment #5830 merged after review and
  passing required CI. Component/job/source-scoped authorization and rejected
  unauthenticated/cross-role operations are acceptance requirements for remote
  adapters.
- Initial code slice adds a normal `agent-index-service` API/controller program
  with explicit repository-independent local component composition, preserving
  existing client and core behavior. The embedding program is not renamed.
  The existing standalone-consumer release mechanism is extended; no second
  plugin or changefile schema is introduced.
- Installed-core contained standalone suite: 68 tests passed, including two
  real isolated zdd deployments, persisted query compatibility and synthetic
  worker adoption. Core boundary/explicit-source/lazy-import selection: 37
  passed with 2 platform skips. Release/materialization/rollback regressions
  pass after repairing fixture dependency closure and a Windows symlink-target
  identity assertion. Code is still awaiting publication and canary eligibility.
- Canary API and warm engine remain healthy through existing fleet maintenance.
  An incumbent indexing run ended partial after embedding read timeouts on two
  sources; a successor incremental worker is active. A short warm-engine query
  remains responsive. Live rollout changes are paused while that CPU/batch
  timeout risk is classified; no worker is cancelled or engine cold-restarted.

### 2026-10-09 - Merge-only pause boundary
- Operator narrowed the current objective to landing existing PR #5863, then
  pausing. No additional implementation, native canary migration or deployment
  is authorized by this slice; the development health-check schedule is stopped.
- The first review identified unconditional exhaustive PR CI and a stale
  documentation limitation. Required Linux/Windows CI now path-gates the
  controller contract smoke; full hosted/deployment coverage remains in
  promotion and manual execution. CI integration is no longer documented as
  deferred. The contained smoke passed 62 tests in 4.27 seconds; runner/workflow
  policy regressions passed 30 tests.
- Phases 2 and 3 remain open under #5768. This API/controller composition is
  not the version-slot installer, a separated database/execution adapter, a
  release reconciler or an authorized live service migration. Resume those
  tracked slices only after the operator lifts the pause.
- The next review found two containment defects in the new test surface.
  Non-finite/nonpositive wall limits now fail before admission. POSIX hosted
  children stay attached to the outer runner instead of creating escape
  sessions; an abrupt-worker-exit regression runs in Linux CI. Windows retains
  nested kill-on-close Job teardown. The full contained Windows standalone
  suite passed 68 tests; runner/workflow regressions passed 35 with the Linux
  process-group test explicitly deferred to its Linux CI lane.
- Follow-up review identified the pre-seam core dependency floor and the new
  registry's missing version-bump test path. Both base/native wheel requirements
  now exclude the currently released `0.10.11-dev1` core and require
  `0.10.12-dev1` or newer; the runtime seam check remains fail-closed. Test
  preparation uses an explicit same-checkout core override (including native
  extras) because `dev` freezes its source version. Actual preparation plus the
  full contained suite passed 68 tests; wheel assertions reject the old core.
  Registry-only changes now trigger the existing version-bump-engine suite.
- Review also required smoke preparation itself to stay lightweight, not just
  test selection. A genuinely fresh smoke environment passed 63 contracts in
  2.32 seconds and contains no FastAPI/uvicorn/NumPy/pyarrow/LanceDB/tree-sitter
  packages. Full preparation retains native extras. Runner/workflow regressions
  passed 36 tests with one Linux-only process-group regression deferred to CI.

### 2026-10-10 - Resuming the independent lifecycle
- Operator explicitly lifted the pause. #5863 has reached released `main` as
  `agent-index-service` `0.1.1-dev1`; native deployment is not inferred from
  promotion. The retained implementation worktree was safely advanced after
  preserving a backup of its already-merged private branch.
- Native process/read-admission health, detailed status and existing warm-engine
  inference were verified without restarting either service or cancelling work.
  A timed-out CLI status alone did not establish failed API health. The host
  currently has only its active executable slot; any upgrade must first establish
  a retained eligible rollback target rather than assume an older slot exists.
- The next bounded slice is a pinned wheel-bundle descriptor and verification
  contract before installation/activation. It supplies integrity, exact version
  selection and compatibility evidence; it does not claim a digest authenticates
  a release or proves its build provenance. Trusted released-source acquisition
  and lifecycle/schema-safe activation remain separate gates.
- Development-only read-only monitoring is rearmed at a long interval. No
  Scheduled Tasks, persistent supervisor, factory-specific integration or live
  migration is introduced by this resumed slice.
- Pinned-bundle verification is implemented without wheel extraction, native
  stack imports or host writes. The descriptor binds five normal distributions
  to exact source/version/digest selections; the independently supplied expected
  revision and dependency checks reject tampered or incompatible candidates.
  Unit/CLI smoke passed 176 tests; the full contained standalone suite passed
  182 before the additional real-wheel build test. That integration test builds
  actual package source copies, rejects the frozen pre-seam core version and
  verifies a temporary release-version fixture. No test version is published.
- Validation tiers: unit and contained native hosting/cutover regression lanes
  exercised. Real wheel-build/descriptor integration also passed. No installer
  or fresh service activation is implemented by this slice, so installer
  clean-room and live external-venue deployment remain explicitly deferred to
  the installation/activation slices. The native production instance is intact.
- Complete contained suite, including the actual wheel-build integration and
  hosted deployment cycles, passed 183 tests. Pinned-release pure contracts are
  part of the base-only path-gated smoke lane; native deployment/build coverage
  remains in the full lane.
- Review extended wheel completeness checks to mandatory RECORD inventory,
  streaming member hashes/sizes and explicit archive/decompression budgets.
  Standard repeatable metadata fields and Core Metadata 2.6 are accepted.
  The complete corrected contained suite passed 244 tests, including real
  package wheels and hosted/cutover regressions. No live indexer change occurred.
- #6047 merged with current-head approving review and green required CI. Its
  approval body still carried a Medium RECORD self-size strictness finding,
  overlooked before merge; an immediate fix-forward rejects both nonempty
  self-hash and self-size with a matching-size regression. Installation work
  remains gated on landing that correction.
- #6051 merged after current-head approval with zero findings and green required
  CI. Release promotion then exposed the already tracked #6050 stale exact
  projection expectation: the production manifest declares selector delivery
  for all five agent-worktrees projections. Its test expectation is corrected
  without changing runtime behavior, so service promotion is not left blocked
  behind a known regression.
- #6053 merged after zero-finding approval and required CI; the promotion fixture
  repair is now on `dev`. Native candidate staging is the next reviewed lifecycle
  slice. Canonical slot logic will be delivered by standard wheel/sdist build
  resource copying, preserving one maintained stdlib primitive and unchanged
  self-contained plugin bootstrap scripts. No over-cap source mirror, renamed
  code or baseline exemption is introduced. Actual wheel/sdist byte equality,
  standalone sdist-to-wheel construction and missing/conflicting-source failures
  passed five packaging integration tests.
- First-touch immutable native candidate staging now builds a verified bundle
  in its final venv path under an exclusive lifecycle lease, snapshots the
  selected artifacts/policy, validates native dependency closure and publishes
  canonical completion last. It does not select, serve, migrate, activate,
  roll back or supervise a host. Existing incomplete/conflicting slots remain
  preserved; failed owned builds clean only their proven-owned incomplete slot.
- Real governed-package/offline uv proof succeeded: first stage, idempotent
  replay, native import/seam probe and candidate inspection, with no active
  markers or host-state creation. The installed-wheel opt-in regression passed
  separately. The full contained suite passed 321 tests with the two Linux-only
  process cases and opt-in fixture initially skipped; actual Linux process
  cleanup validation is being executed in a fresh network-disabled container.
- Fresh Windows clean-room execution is unavailable because local Docker is in
  Linux mode with no cached Windows image. No Docker mode change, image pull,
  production indexer install or migration is inferred from validation.
- Fresh network-disabled Linux clean-room evidence: real subreaper failure and
  timeout descendant cleanup passed two cases, preserving the outer group;
  241 pure release/staging contracts also passed. Approved binary test wheels
  were downloaded on the governed host, then installed offline in the fresh
  box. Its exact owned container and preparation artifacts were cleaned.
- Complete installed Windows suite including real uv first-touch/replay passed
  322 tests, with only the two Linux-specific process cases skipped (covered
  above). Windows temporary-tree cleanup encountered uv cache paths beyond
  ordinary Win32 limits; the standalone runner now uses owned extended-length
  cleanup with bounded transient-lock retries and explicit permanent failure.
  Deep-path cleanup and runner regressions passed 15 tests.
- Staging review repaired process-identity fencing, success-path build scratch
  removal, post-build executable hash revalidation and extended-length owned
  failed-slot cleanup. Updated contained Windows suite passed 337 tests with
  two Linux-specific cases skipped for their separate fresh-container proof.
- Development monitoring later found the existing native API nonresponsive
  despite a listening process and idle event-loop stack. A supported same-version
  non-forced cutover completed with clean drain and restored process health
  after the management command exited; the existing warm engine was not
  restarted. Detailed corpus status remains slow, so no rollout-readiness claim
  or standalone-service migration follows from the restored liveness probe.
- Final Windows cleanup review requires strict Job empty confirmation rather
  than best-effort handle closure. The shared process library now exposes
  explicit terminate/wait/close errors and retains uncertain handles; staging
  preserves candidates on any teardown uncertainty. Shared helper tests passed
  51 cases including real owned child/grandchild termination. Updated complete
  installed staging suite passed 343 tests with two separately covered Linux
  process cases skipped. Existing best-effort close semantics remain unchanged.
- Shared Job-helper integration changes the bridge's frozen authority component
  digest, because that closure intentionally includes `agent_procutil`.
  Authority fixture digest fields and registry hashes are recaptured from the
  final integrated source without changing validity vectors. The contained
  authority corpus/attestation selection passed 42 tests with platform skips.
  A Windows nested-runner failure could not be reproduced in two targeted runs;
  its assertion now includes captured fixture diagnostics instead of hiding the
  inner cause behind exit 18. No passing expectation or visibility check is
  relaxed.
- Current-head staging review tightened build isolation to a minimal bound
  platform environment, admitted only the exact POSIX `lib64 -> lib` scaffold
  for owned failed-slot deletion, made teardown uncertainty exhaustive
  (including unexpected failures/interrupts), and based candidate reporting on
  canonical completion markers rather than receipt presence. The updated full
  installed Windows suite and real offline uv fixture passed 359 tests with
  two Linux-specific process cases delegated to fresh-container validation.
- Windows staging ownership must be acquired while the child is suspended,
  with required Job assignment and no permitted descendant breakaway. An empty
  permissive Job alone is not an ownership proof. The shared helper adds an
  explicit strict mode while preserving legacy defaults; the service declares
  its required released helper floor. The invalid shared-library-named
  changefile is removed; the already-declared consuming-program fanout remains
  the release authority.
- Strict spawn tests passed 63 cases, including actual denied Windows breakaway
  creation and failed assignment before child code executes. The complete
  installed native staging suite and real offline uv fixture passed 371 tests
  with two Linux-specific process skips. Authority fixtures/registry are
  recaptured for the new helper bytes; targeted bridge authority validation
  passed 41 tests with platform skips. No service activation is introduced.
- Fallback-review refinements ensure removable output cleanup is attempted
  even after teardown uncertainty, atomically created receipts use restrictive
  permissions, malformed UTF-8 identifies the lock/policy input, and preserved
  completed-slot conflicts identify their version/path and receipt category.
  The complete installed Windows suite and real offline uv fixture passed
  381 tests with two Linux-specific process cases separately validated.

<!-- backlog-reconciliation:7556:transport-bridge-receiving -->

### 2026-10-28 - Additive Transport/Bridge tracking contracts

Authored direct finite Plan and actual global Validation with continuing

custody after complete current receiving-document and source-contract

research. Normal review, actual merge and complete current readback remain

separate publication gates; no future delivery or disposition is claimed.

Credited metadata-only startup, layered nonactivation and native recovery without treating them as whole assigned-source completion.

Credited current layered resolution, invalid-input refusal, metadata stamping and host-activation repair without claiming every client boundary is qualified.

Credited the CPU functional path, #4345 engine lifecycle, #6074 staging and synthetic image/restart proof at their actual tiers. Hosted feeds, second-host SSH, real CUDA/CPU parity and existing-corpus compatible cutover/rollback remain distinct; fresh isolated creation does not require legacy backfill.
