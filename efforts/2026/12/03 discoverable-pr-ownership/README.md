# Discoverable PR Ownership

## Goal

> We'll also want to improve the way we track such PRs, to make it significantly easier to identify which agent-bound worktrees have each open (the `claims show` or equivalent commands *should* reveal this, but it's a bit clunky any agents don't go straight to it).

- **Slug:** `discoverable-pr-ownership`
- **Repo:** copilot-extensions
- **Branch(es):** Independent proposal and implementation PRs
- **Created:** 2026-12-03
- **Status:** Done
- **Vision:** [PR capability](../../../../visions/plugins/agent-worktrees/pull-requests/README.md), especially foreign-repository addressing and traceable provenance; [Agent fabric](../../../../visions/agent-fabric/README.md)
- **Umbrella issue:** #12957, bounded read-only CO1/CO2/CO6 slice

## Guiding Intent

Make the existing ownership relationship easy to discover in both directions:
an open PR to its source worktree and current bound agent, and a worktree to
all of its open PRs. Reuse repository registration, tracked PR history,
claims, controller/session records and existing observation surfaces.

Recorded origin, a held claim, a current controller and a live session are
different facts. Missing or stale evidence must remain visible, not become
an orphan verdict or authority to adopt another author's work.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Discovery author | Proposal, read-only implementation, focused validation and delivery | #12957 discussion |
| Existing ownership and PR owners | Retain registry, claim mutation, session and provider contracts | Their existing component interfaces |

## Coordination

- **Topology:** A reviewed proposal, then small implementation PRs from the
  same source worktree. No separate daemon, registry or forge client.
- **Host (owns PRs):** Discovery author.
- **Delegates:** None assigned.
- **Handoff:** Preserve this effort's open items and claim scope; an accepted
  transfer is explicit, never inferred from an idle session.
- The [existing repository sweep](../../10/25%20repository-pr-fleet-sweep/README.md)
  remains the one-shot provider-census and selected-cell observation owner.
  Compose it rather than replacing it.
- The rest of #12957 remains open. This slice does not take CO3/CO4 backfill
  or repair, CO5 terminal claim settlement, CO7 selector/routing changes, or
  any other participant's work. It contributes evidence to CO8 without
  claiming the entire issue complete.

## Context

`claims_find_cli.scan_projects`, `claims_owner._project_names` and
`pr_sweep.collect_local` enumerate the adopted-project registry. A
registered source-only repository can have managed worktrees, PR records and
an external controller without being an agent-hosting project. Such records
are then omitted from these scans, and a transitive child can be reported
outside the admitted snapshot.

The existing installed `pr-sweep` already returns a complete provider census
separately from partial ownership observations. Inspection found a managed
source PR in the provider census without a source candidate in that report.
The source repository's explicit claims read did expose its controller.
This motivates fixing coverage and navigation, not building another census
command or making source-only repositories host agents.

This is vision-closing: authorized readers should trace public-safe PR
provenance through the existing private ownership records. Relevant patterns
are one command owner, a-la-carte operation, platform parity, truthful partial
coverage and economical evidence. Discovery never changes publication,
merge, claim, lifecycle or permission gates.

## Request

The Goal preserves the public-safe implementation request verbatim. This
effort covers open PR ownership discovery; unrelated contribution delivery
and deployment decisions are not part of this source plan.

The detailed scope and validation below are **agent-recommended**. The public
coordination claim is
[#12957 comment 7390773150](https://github.com/ThomasMichon/copilot-extensions/issues/12957#issuecomment-7390773150).

## Scope Approvals

The assigned source change includes its ordinary tests, documentation,
review fixes and managed PR delivery. This proposal grants no deployment,
agent launch, repository adoption, claim backfill/release, data mutation,
credential change or lifecycle operation. Existing exclusions and unknown
ownership remain binding.

## Plan

### Phase 1 - Reviewed contract and existing consumer map

- [x] Find and claim the existing public issue; identify the adopted-project
  coverage seam and the already implemented repository sweep.
- [x] Land this proposal through normal review and required CI.
- [x] Map the registered-repository inventory, source worktree tracking,
  controller binding and ordinary PR/worktree status consumers; select the
  smallest compatible shared read seam.

### Phase 2 - Complete selected ownership observations

- [x] Include registered source-only repositories in selected local reads
  without adopting them, enabling agents or probing additional venues.
  Report skipped, unavailable and unreadable stores separately.
- [x] Derive PR identity from its provider authority, repository and number;
  retain source candidates, direct/transitive claims and their holder/path
  independently. Preserve multiple sources and ambiguous relationships.
- [x] Resolve the source's recorded controller chain and current bound
  session through existing owners. Label origin-only, current, stale,
  unavailable and ambiguous evidence; do not infer liveness from a stored ID.
- [x] Reuse the same selected snapshot and existing optional remote transport
  for supported cross-cell observations. No request per historical PR,
  hidden first-use provisioning or new shared service.

### Phase 3 - Ordinary navigation and guidance

- [x] Expose the ownership summary from ordinary PR/worktree status or detail
  entry points, with a direct route to the existing full read-only report.
  Keep a cheap cached view distinct from an explicitly refreshed observation.
- [x] Show every open PR associated with a selected worktree, including more
  than one PR, without silently replacing the set with its latest PR.
- [x] Update owning CLI/claims guidance and document additive fields or
  capability changes. Preserve existing syntax and independently deployed
  callers; do not migrate consumers onto an undeclared new contract.

### Phase 4 - Validate and deliver

- [x] Run focused tests, source lint, install-contract and documentation
  checks; add the required changefile for each changed plugin.
- [x] Drive implementation review and required CI through provider-confirmed
  merge; reconcile the source worktree and its own obligations.
- [x] Verify release inclusion and exercise the ordinary packaged command in
  an isolated synthetic environment. Record any separately authorized native
  venue evidence and unavailable lanes without starting another owner's agent.
- [x] Reconcile all Plan/Validation items and archive this source effort;
  report remaining #12957 requirements without closing the umbrella.

## Validation Plan

- [x] A registered source-only repository contributes its source worktrees
  without a projects-registry entry, adoption write or agent launch; a
  duplicate registration is not double counted.
- [x] Same-looking PR numbers or branches on different provider authorities
  and repositories cannot cross-match. Missing/legacy attribution remains
  explicit; failed provider reads never prove no PRs or no owner.
- [x] Direct and transitive paths retain actual holder/project/depth and
  origin/controller distinctions. Cycles, missing parents, ambiguous
  controllers and stale session records do not become live-owner proof.
- [x] Both directions agree for one worktree with two open PRs; closed or
  merged tracked entries remain distinguishable from the open provider set.
- [x] Partial/truncated/unavailable observations expose their coverage and a
  supported full read; excluded cells receive no probe.
- [x] Ordinary status uses the shared snapshot economically, without a
  provider request per stale candidate, an unconditional fleet scan or a
  mandatory optional service.
- [x] Existing consumers accept the additive contract; focused tests and
  packaged native command execution cover success and explicit unknown or
  unavailable outcomes. No production installation is claimed from mocks.
- [x] Actual review, required CI, merge, release evidence and source-claim
  settlement are recorded separately. No backfill, release, merge privilege
  or lifecycle effect is inferred from finding an owner.

## Proposal

Accepted through [#15360](https://github.com/ThomasMichon/copilot-extensions/pull/15360).
Implementation retains the read-only slice and all existing effect boundaries.

## Journal

- [2026-12-03 - Ordinary navigation implemented](journal/2026/12.03%20ordinary-navigation.md)

### 2026-12-03 - Released package qualified; source effort completed

Promotion [run 47220805321](https://github.com/ThomasMichon/copilot-extensions/actions/runs/47220805321)
succeeded and published Main commit
`68cec205b86cb4c77f7e9eb20d7469a0c2f60ee4`, including implementation
commit `2867699104ddc24febee68063a0ebbb38624e302`. The released
`agent-worktrees` version is `1.30.74-dev1`. Both ownership-status modules in
the released wheel match the selected Main blobs exactly.

The canonical release index and bundle attestations passed verification.
All 20 bundled wheel hashes were checked before an offline installation into
a private copy of an existing dependency environment. The selected interpreter
prefix, import location and installed package version were verified before
executing the ordinary packaged `pr-status --no-live --json` command.

Three native Windows synthetic cases passed: current, stale and unavailable
controller bindings. Each retains two open PRs, a separate merged entry,
explicit refresh routing and `liveness: not-observed`; every input record's
bytes remain unchanged. The bounded supervisor reported exit zero and verified
descendant cleanup. An initial launcher-quoting error and an incorrectly located
synthetic registry were corrected in the test driver only; the passing run
reused the same released package without changing product code or assertions.

This completes the reviewed source and isolated packaged-command scope.
No shared-host update, production installation or live-agent qualification is
claimed. No separately authorized WSL packaged run was available. Adopter
rollout remains with its existing owners rather than becoming an implicit
effect of this archive.

The implementation PRs are merged and their source PR claims are settled.
This archive still follows ordinary review and CI before its own source
worktree settlement. #12957 remains open: CO3/CO4 backfill or repair, CO5
terminal settlement, CO7 routing changes and the rest of CO8 were never part
of this bounded CO1/CO2/CO6 discovery slice.

### 2026-12-03 - Ordinary navigation merged; release qualification next

The navigation slice merged through
[#15374](https://github.com/ThomasMichon/copilot-extensions/pull/15374)
as `2867699104ddc24febee68063a0ebbb38624e302`. Copilot approved the final
head with no open findings; all five review threads are resolved. Required
checks passed after one ordinary refresh of an approval evaluation that
predated the review. Managed completion verified the merge without bypassing
the review gate. The source reconciled and its terminal PR claim is released.

The release snapshot `78ab149286b7f21b56eb22d8267e7f3fe55e2d16` does not
yet contain ordinary-status ownership integration. The next acceptance item
is release inclusion, then the ordinary packaged CLI against isolated
current, stale and unavailable fixtures with two open PRs. No production
update, installation or live-owner proof follows from this merge.

### 2026-12-03 - Controller snapshot merged; ordinary navigation next

The controller-evidence slice merged through
[#15369](https://github.com/ThomasMichon/copilot-extensions/pull/15369)
as `4556b1da1125d7382e024a5c344db66cbc1bd542`. Copilot approved the corrected
head with all three findings resolved and no open issues. Required checks
passed after refreshing an approval-status evaluation that preceded the
review. Managed completion verified the merge without bypassing the review
gate; source reconciliation and terminal claim settlement completed.

The selected-observation phase is complete. The next slice adds economical
recorded ownership and the complete recorded open-PR set to tracked
`pr-status`, plus controller presentation in the existing human sweep.
It reuses the named-record resolver and snapshot lineage rather than
scanning every worktree from a status command. Session-only references outside
the selected records remain unavailable. Release inclusion, packaged execution
and the full effort's acceptance remain open.

### 2026-12-03 - Snapshot-constrained controller evidence implemented

The local sweep now attaches version-one ownership evidence to each root and
its claims/candidates. Recorded claim owner, parent session, head, explicit controller
relations and successor lineage remain separate facts. The existing controller
resolver accepts an injected target reader; ordinary callers keep their prior
behavior, while the sweep resolves only admitted records and never reads a
session tree or additional venue. A session-only relation needs one unique
admitted binding. Foreign, missing, stale and ambiguous evidence stays visible,
and no stored session ID becomes process-liveness proof.

Review corrections keep mutable claim ownership separate from parent-session
provenance and preserve an explicit incomplete-controller-metadata flag beside
parsed findings. Named alias proofs are captured before snapshot projection,
so neither controller resolution nor repeated claim traversal rereads a ledger.

The optional response field preserves the existing sweep syntax and outer
version. Older peers may omit it; receivers validate supplied ownership without
requiring coordinated upgrades. Focused controls cover two PRs from one source,
actual claim-holder paths, successor versus origin, stale and ambiguous
controllers, selected-cell locality, unchanged record bytes and legacy/current
transport shapes. Ordinary status navigation, review/release and packaged
execution remain separate unfinished work.

### 2026-12-03 - Existing controller and navigation owners mapped

The selected seam is the existing local sweep snapshot: it already admits
records by machine/environment and joins PR identity by provider authority,
repository and number. `controller_lineage.controller_findings` owns explicit
controller and successor resolution; reuse it with snapshot-constrained
inputs rather than deriving another ownership graph. Session-only relations
outside that snapshot must remain unavailable, not trigger extra venue or
session-tree reads.

Ordinary worktree serialization already exposes controller findings and
tracked PR history. Tracked `pr-status` presents only the active PR by default,
and explicit-target status forwards to the existing provider snapshot.
Implement the selected controller observation first, then compose concise
navigation into the appropriate existing status surface. Keep recorded
binding distinct from native liveness, origin metadata and held claims;
keep cheap status separate from an explicit full sweep. No new registry,
daemon or source-repository adoption is needed.

### 2026-12-03 - Registry coverage merged; controller navigation remains

The coverage slice merged through
[#15363](https://github.com/ThomasMichon/copilot-extensions/pull/15363)
as `bb7183fd2e8cacc0a6d67787f650332963fec1c2`, after exact-head Copilot
approval with no findings and all required checks passing. One ordinary
rerun refreshed an approval-status evaluation that preceded the review.
Managed completion verified the merge without bypassing the review gate;
the source worktree reconciled to the merged commit.

The next slice maps the existing controller and status consumers, then
adds read-only navigation through their shared ownership evidence. Release,
packaged execution and the remaining Plan/Validation items stay open.

### 2026-12-03 - Source-only registry coverage implemented

Claims discovery, reverse-claim lookup and the local repository sweep now
reuse the existing registered-project union. Duplicate adoption/registration
is deduplicated; missing stores are explicit errors, while unreadable
registries preserve the existing failure path. The sweep uses the canonical
tracking-directory resolver and retains its selected machine/environment
snapshot and provider-authority joins.

Focused validation passed 201 cases, including a registered source-only
worktree with two open PRs, reverse claims, unchanged registry/record bytes,
unreadable registries, missing stores and excluded/foreign observations.
The six touched Python files pass the whole-file strict ratchet on both
declared platforms; annotations do not admit the unchanged plugin as strict.
Existing locality fixtures now supply the reporting context used by the
record reader, with historical labels retained as explicit legacy inputs.

This is only the coverage slice. The current controller/session summary,
ordinary status navigation, implementation review, release and packaged
execution remain open. No repository adoption, agent launch, claim mutation
or runtime installation was performed.

### 2026-12-03 - Proposal accepted; selected registry coverage first

The proposal merged as `6485b715faf37b54b23bbce92616d4ab5fb4b419` after
current-head Copilot approval and required checks. The source worktree
reconciled to the reviewed plan. The initial approval-status evaluation
predated the review; one ordinary author-owned rerun refreshed it successfully.

The first implementation slice reuses
`allocation_link_discovery.registered_projects`, the existing union of adopted
projects and registered repositories, in claims discovery and the local sweep.
It preserves their output schemas and selected-cell boundaries. Controller
summaries and ordinary status navigation remain subsequent work, not completed
by enumerating additional tracking stores.

### 2026-12-03 - Discovery slice proposed

Read the complete #12957 contract and claimed only its read-only discovery
slice. Reproduced the omission through the existing installed repository
report and isolated the adopted-project-only scan in source. Confirmed the
target's effort capability and reused the existing source worktree. The
proposal precedes implementation; synthetic validation will retain the
source-only and multiple-open-PR cases.
