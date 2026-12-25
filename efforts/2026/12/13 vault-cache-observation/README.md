# Vault Cache Observation

## Goal

> Implement native Vault observation-only inspection and deliver it end to end

- **Slug:** `vault-cache-observation`
- **Repo:** copilot-extensions
- **Branch(es):** Independent proposal and implementation PRs against `dev`
- **Created:** 2026-11-28
- **Status:** Done; source/release and isolated Windows qualification complete
- **Vision:** [Vault](../../../../visions/vault/README.md), especially
  discovery without ceremonies, honest readiness and secret-free presentation
- **Umbrella issue:** [#14983](https://github.com/ThomasMichon/copilot-extensions/issues/14983)

## Guiding Intent

Inspection must establish what the selected receiver can actually observe
without changing the protected state being inspected. A credential-free
verification response does not imply observation-only behavior.

Keep observation separate from explicit maintenance, credential acquisition and
installation management. Reuse Vault's existing service, context selection,
transport and protection owners rather than adding a second protected-store
reader, a provider fallback or another daemon.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| `jointed-conduit` | Proposal, native implementation, tests, review and release qualification | Issue #14983 and its linked PRs |

## Coordination

- **Topology:** A reviewed proposal followed by bounded implementation PRs.
- **Host (owns PRs):** `jointed-conduit`.
- **Delegates:** None assigned.
- **Handoff:** Preserve the issue, remaining Plan/Validation Plan items and
  concrete source/release/qualification state with any accepted successor.
- Preserve #12900's existing selected-policy, warming and consumer work.
  Existing Vault lifecycle, protection, recovery and installer owners retain
  their responsibilities; this effort does not replace them.

## Context

The selected-service `cache-status` client currently delegates to verification.
`cache_maintenance.handle` calls `ServiceCacheStore.record`, whose legacy-rotation
handling can discard records, advance revocation fences and rewrite protected
storage. The shared store guard can also create coordination artifacts.

Ordinary service pings process password lifetime before returning status. That
can clear retained authentication state even without a credential read.
The existing health-only ping supplies a narrower discovery seam; the new
operation must also avoid ordinary dispatch's lifetime and provider processing.

The [service-contract evolution pattern](../../../../docs/patterns/service-contract-evolution.md)
requires support discovery from the actual running peer, not package-version
equality. The [architecture principles](../../../../docs/patterns/README.md)
favor one existing owner, a proportionate boundary and portable behavior.
This closes existing Vault vision intent; no vision amendment is proposed.

## Request

The assigned source-capability request is:

> Implement native Vault observation-only inspection and deliver it end to end

The source delivery includes focused tests, normal review/CI, authentic release
verification and permitted native qualification. A reviewed plan does not
authorize production credential access, unlock, migration, deletion, service
replacement or an adopter's deployment. Those effects retain their owners and
applicable authorization.

## Plan

### Phase 1 - Reviewed contract

- [x] Claim the generic source stretch in #14983 and reconcile adjacent work.
- [x] Merge this proposal before implementing the capability.
- [x] Finalize a small, versioned receiver-owned observation contract and its
  compatibility/refusal behavior through the existing Vault boundary.

### Phase 2 - Native provider and client

- [x] Implement a supported service observation operation and explicit CLI
  surface, separate from verification and population.
- [x] Advertise support through the existing health-only discovery response;
  bind the request and response to the selected context and running receiver.
  Neither discovery nor dispatch may trigger password expiry processing,
  warming, provider acquisition, a ceremony or service activation.
- [x] Observe a coherent selection using existing protection and coordination
  owners without creating missing locks or protected state. Report busy,
  missing, invalid, unreadable and changed-selection states truthfully.
- [x] Return sufficient non-secret qualification metadata for the selected
  compartment/recovery state, primary/key protection and envelope, applicable
  replica, legacy rotation, relevant revocation fences and record validity.
  Distinguish an unavailable predicate from a negative result; retain partial
  results without calling an incomplete observation successful qualification.
- [x] Preserve ordinary reads, explicit maintenance, expiry, rotation,
  revocation and anti-resurrection behavior. Do not repair state, rewrap keys,
  compact epochs or publish a replica while observing.
- [x] Reject unsupported receivers explicitly without invoking old status or
  verification, using caller-owned protected storage, changing providers or
  replaying an uncertain request.

### Phase 3 - Qualification and delivery

- [x] Add the focused validation below, update authoritative Vault
  documentation and include the plugin changefile.
- [x] Pass the repository's applicable lint, typing, unit, install/contract and
  documentation checks under its contained runners.
- [x] Drive implementation review and required CI through merge, then verify
  the authentic promoted release separately from the contribution merge.
- [x] Qualify the released native receiving boundary in an explicitly owned,
  isolated fixture with synthetic credentials and protected artifacts.
  Record unsupported platforms or receiving states rather than infer parity.
- [x] Reconcile the complete Plan/Validation Plan and issue. Adopter rollout
  and actual consumer acceptance remain distinct from source/release evidence;
  no production acceptance is claimed by this effort's fixture.

## Validation Plan

- [x] The actual CLI/parser, selected transport and service dispatch exercise
  the observation boundary; tests do not mock past the potentially mutating
  store or lifetime-processing path.
- [x] Existing native and portable protection fixtures cover current and
  legacy records/key envelopes, selected recovery compartments, replica
  agreement/failure, rotation journals, relevant revocation fences near
  compaction and blocked service bindings.
- [x] Missing files or locks, corrupt/unreadable state, unsupported protection,
  ownership mismatch, contention, selection changes and partial observations
  are explicit outcomes. No missing artifact is created as a diagnostic aid.
- [x] Before/after assertions cover protected cache/key bytes, epoch metadata,
  replicas, recovery markers and directory membership. Observation does not
  populate, refresh, discard, rotate, rewrap, compact, repair or unlock.
- [x] Secret values, key material, decrypted payloads, private paths and
  unrelated credential inventory never appear in replies, errors or logs.
  Provider calls and authentication-state expiry are forbidden controls.
- [x] New/new peers use the advertised contract; new clients with older,
  malformed or rolled-back receivers refuse before the observation request.
  Existing clients retain their prior operations against the expanded provider.
- [x] Existing credential reads and explicit maintenance still enforce
  freshness, invalidation and anti-resurrection. Observation cannot make a
  revoked value usable or roll back revocation history.
- [x] Keep required CI actor-free and change-scoped. Real transport, process and
  native-protection assertions stay in focused, contained integration/native
  lanes; do not add an exhaustive matrix to required PR CI.
- [x] The promoted release contains the implementation and its declared
  contract; the isolated native receiving fixture proves the actual executing
  generation, unchanged protection and secret-free results.

## Proposal

Add a distinct observation contract,
`agent-vault.cache-observation` version 1, and an explicit inspection command.
Keep existing maintenance semantics unchanged. Extend the existing health-only
advertisement rather than introducing a prerequisite handshake or inferring
support from the latest installed payload.

Expand the provider first and enable the client only after that selected
receiver advertises compatible support. No old operation is retired in this
slice. A provider rollback or missing capability produces an explicit
unsupported result, never a mutating compatibility fallback.

Ordinary request accounting and acquisition/release of already-existing locks
must be documented separately from protected artifacts. Observation is a
point-in-time snapshot, not approval for later maintenance: effect owners still
recheck their own preconditions at the effect boundary.

## Journal

### 2026-11-28 - Proposal

- Claimed #14983 after checking existing cache issues and active Vault work.
- Reconciled the current verification/store path and ordinary dispatch against
  the Vault vision and version-skew-safe service-contract pattern.
- Proposal only: no runtime implementation, release or production operation.

### 2026-11-28 - Reviewed proposal

- Proposal #14986 merged after current-head Copilot approval and required
  checks; the implementation tracker remains open.
- The source worktree reconciled onto the merged contribution before beginning
  native provider/client implementation. Runtime, release and qualification
  obligations remain open.

### 2026-11-28 - Source implementation

- Implemented the version-1 running-receiver contract and `cache-inspect`,
  separate from existing status, verification and population semantics.
- The contained focused packet passed 172 tests, including actual parser/TCP
  dispatch, unchanged protected bytes and directory membership, native DPAPI,
  machine-copy agreement, recovery coordination, legacy key envelopes and a
  revocation ledger near its capacity limit.
- Whole-file strict checks passed for the eleven changed Python files on both
  Linux and Windows checker targets. Touched-code lint, documentation
  consistency and the runtime install-contract guard passed.
- An expanded existing generation suite recorded an expired eight-second
  backend fixture; that unchanged case passed its bounded isolated retry.
  No timeout, lifecycle behavior or required check was weakened.
- Required review/CI, authentic promotion and released native qualification
  remain open. No production credential access or adopter rollout is claimed.

### 2026-11-29 - Partial observations and focused qualification

- An unavailable decryption backend must not turn an existing primary into a
  readable empty store. Inspection now leaves those record predicates unknown.
- Per-artifact witness and read failures retain independent metadata while
  keeping the snapshot incomplete; readability transitions still invalidate
  the snapshot. Nine regression cases cover these outcomes without writeback.
- Extracted cache parser registration and pure health metadata into their
  existing responsibility boundaries, keeping the large CLI/service modules
  below their shrink-only ceilings. Health composition retains the service's
  build, generation and handoff bindings.
- Updated the actor-free attachment fixtures to execute the actual health
  builder and observation description, not a copied implementation. The
  admitted inventory and five-minute CI budget are unchanged.
- The focused native/regression packet passed 191 tests. The portable
  attachment/presentation cohort passed 103 tests under bounded containment;
  changed-file strict typing passed on both checker targets, as did lint,
  module ceilings and staged blob-size checks.
- The full unit packet is not locally qualified: a Windows run failed, and
  the narrowed export-consumer cohort refused its POSIX destination before
  reaching the modeled writer. The exact Linux CI packet remains required;
  neither its inventory nor its checks are weakened for the local limitation.

### 2026-11-29 - Reviewed implementation merged

- Implementation #15002 merged as
  `57e41c1ae61bf25f128b628b4bdea1791433f0f0`, following current-head Copilot
  approval and successful required CI. The Linux unit/coverage packet, strict
  typing, source guards, install contract and documentation checks passed.
- Manifest-only conflict reconciliation retained every upstream node and the
  three observation controls without changing the approved runtime, tests,
  documentation or five-minute packet budget.
- The source reconciled past the verified squash merge through its guarded
  completion owner, retaining a recovery reference. The effort remains active:
  authentic promotion and the released native receiving fixture are next.
  No production rollout or consumer acceptance is inferred from this merge.

### 2026-11-29 - Released native qualification

- The implementation is available on `main` at
  `6ece44d3a5bb35ac928f64675586467553888e33`, with `agent-vault`
  `0.1.388-dev1`. Successful contents reads verified that all nineteen shipped
  implementation, documentation and test artifacts match the reviewed bytes.
  The release policy intentionally excludes contributor efforts and consumes
  pending changefiles; neither is an executing artifact.
- Acquired the pinned release and executed its three observation test modules
  against isolated synthetic state on native Windows. All 46 tests passed
  without skips under the bounded supervisor, which verified process cleanup.
  Module-origin checks confirmed that the service and observation implementation
  executed from that release, not an installed runtime or contribution checkout.
- The packet exercises real CLI/TCP dispatch and receiver compatibility,
  native DPAPI primary and machine-copy decoding, selected recovery, bare and
  protected key envelopes, near-compaction revocations, partial observations,
  protected-byte preservation and secret-free results. A test-only environment
  reported one unknown asynchronous-fixture configuration option; the packet
  does not depend on that plugin and had no collection or execution failure.
- The full plugin runner's dependency preparation failed before collection.
  The successful narrower packet used separately seasoned test-only
  dependencies and the released source/library paths, without changing the
  runner, installer or installed Vault. Required implementation CI remains
  separately green; no required check was replaced or weakened.
- Source/release qualification resolves #14983. Native Linux/macOS protection
  and installed production receivers were not qualified by this Windows packet.
  Adopter rollout and actual consumer acceptance remain with their existing
  owners, outside this source effort's completion claim.
