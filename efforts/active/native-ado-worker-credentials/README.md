# Native ADO Worker Credentials

## Goal

Fix the blocker.

- **Slug:** `native-ado-worker-credentials`
- **Repo:** copilot-extensions
- **Branch(es):** independent review-first plan and implementation PRs to `dev`
- **Created:** 2026-12-15
- **Status:** Active
- **Vision:** [one-surface-no-forking](../../../visions/plugins/agent-worktrees/pull-requests/README.md#one-surface-no-forking)
- **Umbrella issue:** #16470

## Guiding Intent

Allow native ADO observation and source publication to compose an already
authorized credential owner without changing exported worker policy, confusing
Bearer credentials with PATs, or introducing a second publication mechanism.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Driver | Own plan, implementation, review and delivery tracking | This effort and #16470 |
| Maintainer | Review and accept contributions; own release authorization | Repository PR review |

## Coordination

- **Topology:** sequential plan and implementation PRs; existing native owners retained.
- **Host (owns PRs):** Driver.
- **Delegates:** none.
- **Handoff:** retain open acceptance items here; no ownership transfer by implication.

## Context

Issue #16470 records the native authentication composition gap. Worker exports
deliberately omit executable credential acquisition. The existing typed
observation path preserves scheme and target binding, while the ordinary ADO
provider treats explicit raw tokens as PATs or falls back to local Azure CLI.
An available credential relay alone therefore does not establish native support.

This closes the existing provider-neutral capability vision, not a new forge
client. Follow [composition and proportionality](../../../docs/patterns/README.md)
and [contract evolution](../../../docs/patterns/service-contract-evolution.md).
Credential issuance, downscoping and authorization remain with their current owner.

## Request

Operator: "Fix the blocker". This bounded source assignment addresses #16470.
The effort covers the generic native authentication gap, not unrelated tooling.

## Scope Approvals

Source changes, focused validation and normal contribution delivery are assigned.
Plan review does not authorize deployment, credential-policy changes, shared
service restarts, forced claims, raw publication fallbacks or human approval.
Retain worker policy, source ownership, history protection and native PR gates.

## Plan

### Phase 1 - Review the composition
- [x] Merge this public plan through automated review and Maintainer acceptance (#16476).

### Phase 2 - Implement the bounded native path
- [x] Compose existing typed credential acquisition separately from immutable target policy.
- [x] Expose scheme and real expiry from the existing credential owner through a supported adapter.
- [x] Enable native ADO observation and provider provenance used by source publication.
- [x] Preserve the existing native Git transport and its credential helper, source checks and leases.
- [x] Document supported selection, errors and exact-runtime capability discovery.
- [ ] Land focused implementation, changefiles and acceptance evidence through the normal PR flow.

### Phase 3 - Deliver and verify
- [ ] Track promotion separately from merge; identify the authorized rollout owner.
- [ ] Verify the original adopter through supported native commands after authorized installation.
- [ ] Mark Done only after all acceptance is resolved or transferred to a named tracked objective.

## Validation Plan

- [x] Prove Bearer and PAT Basic are distinct; reject absent, malformed, expired or wrong-target material.
- [x] Prove credential acquisition failure cannot silently fall back to ambient credentials.
- [x] Prove worker-policy bytes, target selection and claimant/source custody remain unchanged.
- [x] Exercise the real credential adapter boundary with synthetic material; never fabricate expiry.
- [x] Exercise native observation, fenced source push and independent provider-head readback together.
- [x] Preserve source refusal cases: dirty/wrong workspace, moved head/base, wrong remote and divergent history.
- [x] Preserve partial/unknown push outcomes without an automatic second mutation.
- [x] Cover old/new callers, unsupported runtime selection and rollback without effectful syntax probing.
- [x] Run affected plugin tests, lint and install-contract gates under repository containment.
- [ ] Record authorized installed-adopter proof separately from synthetic tests and source merge.

## Proposal

Reuse the existing typed credential-command contract and credential owner rather
than exporting token commands into worker policy or adding another broker.
Operation-scoped credential selection must preserve explicit authentication,
actual expiry and target binding. Read-only credentials cannot authorize a
mutation. Source publication continues to use the native Git path and its
approved helper; any required provider reads use the appropriately scoped native
credential seam, not a shell publisher or local Azure CLI login assumption.

Implement inside the existing operation where practical. Any additive interface
must advertise support from the executing runtime, retain legacy behavior when
unselected, refuse unsupported requirements before effects, and follow
provider-first expansion. No legacy form is retired by this effort.

The adapter must preserve the owner's own denial and expiry semantics, avoid
secret-bearing diagnostics, and introduce no durable secret cache or inferred
PAT/Bearer classification. A raw token-only helper response is not a typed
credential and cannot be relabelled with an invented lifetime.

## Journal

### 2026-12-15 - Planning
- Claimed #16470 and traced the existing policy, native provider and relay seams.
- Runtime implementation and deployment have not started; plan review is the next gate.

### 2026-12-15 - Implementation admitted
- Plan #16476 merged as `56625d4e9d`; the driver synced and started Phase 2.
- Selected bounded adapter: relay-backed typed ADO observation with actual Azure token expiry;
  native source push keeps Git credentials separate and verifies the provider head independently.
- No installation, credential-policy amendment or live adopter operation is authorized by this merge.

### 2026-12-15 - Focused implementation validation
- Worktrees: 18 focused source-publication cases and 119 author/credential cases passed.
- The initial combined packet reached its 300-second execution deadline without an assertion
  failure; bounded source and unit packets passed without increasing that deadline.
- Codespaces: 88 passed, 5 Windows/POSIX skips; frontend: 107 passed, 2 skips.
- The real inline Python adapter and Node wrapper ran against synthetic private relay input;
  this is not full Linux shell qualification or installed-adopter proof.
- Touched Python lint, install-contract, version consistency and helper syntax checks passed.
- Implementation review, required CI, Maintainer acceptance, promotion and authorized rollout
  remain open. Other native author-operation authentication is unchanged.

### 2026-12-15 - Implementation PR #16484
- Addressed all five first-review findings: no typed secrets in process arguments,
  canonical endpoint binding and retained helper-cleanup custody with push outcome.
- Added focused typed test modules rather than converting unrelated legacy test suites.
- Revised publication cases passed in bounded packets (11 plus 4 cleanup cases);
  CLI cases passed (3), adapter cases passed (14 with 1 POSIX skip), frontend passed (6).
- Whole-file strict typing passed for all nine changed Python files on Linux and Windows;
  touched lint, helper syntax and install-contract checks passed.
- Continue PR review and required CI monitoring. Maintainer acceptance and live delivery
  remain separate gates; the effort stays open.
