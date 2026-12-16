# Native Target Preference Authority

- **Slug:** `native-target-preference-authority`
- **Repo:** copilot-extensions
- **Branch(es):** Serial plan, implementation and completion PRs targeting `dev`
- **Created:** 2026-10-16
- **Status:** Active
- **Vision:** [Agent Bridge](../../../visions/plugins/agent-bridge/README.md), ownership clarity and negotiated contracts; [Agent Fabric](../../../visions/agent-fabric/README.md), derive-don't-duplicate and proportionate trusted cooperation
- **Umbrella issue:** #5708
- **Sub-issues:** None

## Guiding Intent

Extend opt-in execution-user preference inheritance to explicitly supported
native Windows and Linux/WSL launch boundaries. Read the executing user's
settings only when their authority is bound to the selected execution space
and final owned child. Preserve explicit choices, intentional providers,
confirmed resume selections, and the public caller-settings default.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Native authority driver | Contract, implementation, contained validation and PR stewardship | Managed source worktree `lopsided-axle-1811`, issue #5708 |

## Coordination

- **Topology:** Serial plan, implementation and completion PRs.
- **Host (owns PRs):** Native authority driver.
- **Delegates:** None; independent design/implementation review is read-only.
- **Handoff:** Journal exact source and validation state here; retain every open
  release or acceptance obligation through a named continuation.
- **Adjacent owners:** #7069 owns derived resolver identity; #6987 owns
  read-only locality; #5839 owns cross-registry allocation/ownership; #7057 owns
  owner-label migration. Existing native cold-resume work retains its source
  and lifecycle scope. Coordinate overlapping modules before editing; do not
  take another live driver's checkout.
- **Deployment:** Source publication does not authorize installation, service
  restart, account/credential changes, or paid model probes.
- **Current slice:** [Traced native contract](native-contract.md), documentation
  only. Canonical Host/preference code now belongs to `libs/copilot-driver-core`;
  Bridge compatibility facades are not a second implementation owner.

## Context

The foundation in #5860 added target-settings as an opt-in policy. The trusted
Linux container launcher in #5968 supplied an execution-bound receipt through
the existing Session Host. The remaining #5708 scope explicitly excludes native
Windows and undeclared opaque launchers because configured executable names and
caller-side settings reads do not establish final execution identity.

The current receipt verifier binds Linux container instance/user, process-start,
namespace, home/workspace hashes and the attributable Host implementation.
Native targets must not masquerade as container instances or inherit POSIX
FD/exec assumptions on Windows. Conversely, native support should not create a
new daemon, session owner, identity registry, or redundant general attestation
service within an already trusted local control boundary.

This is vision-closing on ownership clarity, target-local process ownership,
cross-platform parity, negotiated compatibility, and derive-don't-duplicate.
The design follows `docs/patterns/README.md`: preserve existing safeguards and
make new ones earn their cost against concrete identity/provenance failures.

## Request

Public-safe summary of the approved scope: extend #5708's opt-in target authority
to native Windows and Linux/WSL through reviewed design and implementation.
Preserve independent execution spaces, explicit/operator selections, intentional
backends, fail-closed missing authority, and truthful ACP capability reporting.
No live rollout or credential operation is included.

## Plan

### Phase 1 - Reviewed native contract

- [x] Claim the remaining native slice under #5708 and land this plan before
  implementation (#7107).
- [x] Trace the existing native/SSH Host acquisition, execution-space selection,
  process creation and preference application seams against current source;
  see the [source ownership table](native-contract.md#current-source-ownership-and-insertion-points).
- [x] Independently review the [native declaration, authority, negotiation and refusal contract](native-contract.md) before source changes (#16459).
- [ ] Confirm module boundaries with current receiving/lifecycle owners; consume authoritative identity, not another standing selector.

### Phase 2 - Shared validation and native adapters

- [ ] Extend the existing Core receipt/Host path with bounded native adapters; preserve caller-settings and strict container behavior.
- [ ] Bind selected space/user, home/settings/workspace and final child using Windows token/creation or Linux process/namespace proof.
- [ ] Support declared same-user direct Windows creation only; Host owns the real PID/stdio, with no relay, impersonation, elevation or exec emulation.
- [ ] Reject undeclared shell/batch, cross-user and opaque identity-changing launchers; no basename, guessed home or fabricated instance authority.
- [ ] Preserve private launch binding, replay/substitution/skew refusal and the existing cleanup, containment, stdio/PTY and windowless owners.
- [ ] Preserve explicit/profile/provider and confirmed-resume precedence; require ACP offered values/readback and truthful unsupported context.
- [ ] Update owning preference/lifecycle docs and add required implementation changefiles.

### Phase 3 - Validation, merge and release evidence

- [ ] Run contained native Windows/Linux process and preference/resume compatibility tests.
- [ ] Obtain independent authority/lifecycle review, current-head Copilot verdict and required checks before normal merge.
- [ ] Verify covering promotion separately; retain installed/runtime acceptance with its authorized owner.
- [ ] Resolve or transfer every Plan/Validation item, land the completion/archive delta and release the source effort.

## Validation Plan

- [ ] Real inert children with unequal caller/target settings prove final user/home/settings/workspace/process binding on both platforms.
- [ ] Reject missing, malformed, oversized, replayed or mismatched authority and substituted/exited children before readiness; no caller fallback.
- [ ] Prove actual Windows handles/token/creation identity and owned-tree failure/cancellation cleanup; no console/focus takeover.
- [ ] Reject cross-user, shell/batch and identity/home/space changes before effects; WSL uses a guest-local Host, never its Windows carrier.
- [ ] Preserve caller mode, strict container proof, explicit/local providers and confirmed resume/load.
- [ ] Fake ACP offered choices/set/readback prove required intent, RPC failure/refusal and unsupported context without inference or credentials.
- [ ] Keep required smoke path-gated; exhaustive subprocess proof belongs in existing full/platform lanes.
- [ ] Audit public docs/changefiles and distinguish tested source, release, installation and live acceptance.

## Proposal

The [proposed contract](native-contract.md) owns the source trace, native
declaration, strict schemas, platform creation, precedence and skew matrix.
Reuse Core's existing Host/creation/attachment; add no process owner, identity
database, credential broker or general attestation service.

## Journal

### 2026-12-15 - Provider-first native receipt reader
- #16459 merged as `4466fbd26a` after current-head approval and required CI.
  Core's next packet adds a strict launch-bound v3 reader and focused tests.
- No adapter, declaration, capability advertisement or HELLO acceptance is
  enabled; existing readers reject v3. Caller/container behavior is unchanged.
- Receiving/lifecycle coordination and native proof remain integration gates.
- New packet: 37 passed; wider packet: 147 passed, 6 skipped, 3 closure/materialization failures tracked in #5708, not waived.

### 2026-12-15 - Current Host trace and concrete native contract

- Resumed the reserved #5708 continuation in source-only worktree
  `lopsided-axle-1811`; the prior source checkout is unavailable. The original
  driver transferred its stale binding to this successor under the same effort,
  not to another product or agent.
- Traced both ordinary and registered Host startup, candidate resolution,
  strict container proof, HELLO receipt admission and ACP application. Core now
  owns the implementation; Bridge's old paths are compatibility imports.
- Proposed the [native contract](native-contract.md): receiver-owned direct
  declaration, optional executing-Core support, closed native receipt v3,
  same-user Windows handle/token binding and guest-local Linux identity.
  Existing container schemas, caller defaults and receiver/lifecycle gates stay.
- Adjacent identity/locality/migration issues #7069/#6987/#7057 are closed;
  #5839 retains allocation ownership. This documentation slice does not edit
  their source or claim that all lifecycle/receiving owners have approved
  implementation boundaries.
- Concrete contract review remains a Phase 1 gate. No adapter, launch, settings,
  registration, credentials, inference or rollout was executed by this slice.

- [October proposal and source-landing journal](journal/2026/10.16-19-native-proposal.md)
