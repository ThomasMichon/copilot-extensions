# Bounded native GitHub snapshot batches

Back to [Durable PR-Watch Delegation](README.md).

**Status:** Native provider, optional caller, App-free check identity (#15915/#15933),
prelaunch-deferral preservation (#15941), normal release promotions (#15936/#15944),
and live L1 serving qualification are complete; broader parent effort items (L2–L8)
remain open.
**Tracking:** [#14306](https://github.com/ThomasMichon/copilot-extensions/issues/14306),
part of [#6007](https://github.com/ThomasMichon/copilot-extensions/issues/6007).
The following implementation and validation slices are agent-recommended.

## Purpose and existing owners

Reduce repeated native process, credential and REST collection work when the
existing PR observer refreshes an admitted GitHub population. Do not increase
its selected population, fairness quotas, native concurrency, cycle lifetime
or provider allowance to compensate for per-PR overhead.

This closes the PR-service vision's
[efficient and fair observation](../../../visions/plugins/agent-pull-requests/README.md#efficient-and-fair-observation)
intent. It follows
[service contract evolution](../../../docs/patterns/service-contract-evolution.md)
and composes the existing Worktrees provider, renewable observation credentials,
native process/capture owner and PR-service projection/replay. It adds no
observer, credential issuer, daemon or private forge implementation.

## Native provider contract

The proposed optional `agent-worktrees.pr-snapshot-batch/v1` operation accepts
one explicitly configured GitHub.com repository and one to ten distinct
positive PR numbers. Select a fixed GraphQL query from source and pass only
validated repository, PR and collection-cursor variables. There is no raw-query,
fragment, endpoint or mutation input. The transport performs POST queries to
the selected API's `/graphql` endpoint; scalar REST behavior remains unchanged.
GitHub Enterprise and other providers are explicitly unsupported by this first
optional profile, without disabling their existing scalar operations.

Use the existing typed observation credential source before every HTTP send.
Retain its caller-selected acquisition, expiry, process cleanup and capture
limits. Keep the existing direct transport's HTTPS, HTTP/1.1, no-proxy,
no-redirect and no-retry properties. Do not expose credentials in argv,
diagnostics or response data.

The fixed query requests candidate/lifecycle, labels, numeric review identity
and provenance, and observed check/status metadata. It does not request bodies,
threads, diffs, source or logs. Bound each connection page to 100 and the
template's worst-case fanout to 8,192 nodes per query. The bounded connection
count predicts the documented minimum primary cost of one point per query;
require valid cost/remaining/reset evidence and refuse further operation
reads on unexpected cost, exhausted quota, throttling or missing quota data.
HTTP request accounting and GraphQL primary points, secondary limits and
node limits remain distinct.

Return typed per-requested-PR results and bounded quota/backoff metadata.
Preserve exact selected provider/endpoint/repository/PR identity and head/base
evidence. Missing or inaccessible PRs, GraphQL errors, repeated cursors/IDs,
candidate changes or incomplete required collections remain unavailable,
not empty complete populations. Unscoped errors invalidate the batch.
Pagination stays inside the caller's original whole-operation budget;
do not restart the budget for a new PR or collection.

Qualify GraphQL normalization against the existing REST contract: numeric
review IDs and timestamps, dismissed/older reviews, unknown mergeability,
legacy statuses and check-runs, bounded failure diagnostics, incomplete checks,
and merged/closed PRs. Matching field names alone do not prove equivalence.
Keep the existing 1-MiB capture boundary and explicit oversize refusal.

## Caller and durable backoff contract

Declare native support through the existing selected-runtime contract before
an optional caller uses the new operation. Omitted batch configuration retains
the scalar call shape and supported legacy behavior. Explicit selection on a
missing/incompatible provider refuses before acquisition; do not probe by
calling the new operation and then replaying scalar requests.

The existing observer may group only its already-selected targets of the same
native binding. Different providers, accounts, repositories, credentials or
bindings cannot share a batch. Preserve its fair member/departure selection,
writer lease, per-PR projection/replay and actual native join/drain ownership.
Missing or partial results cannot close watches or members, erase retained
facts, revive withdrawn interest or become synthetic cleanup receipts.

Selected unregistered cache members may pack across intervening scalar cache
reconciliation reads while preserving selected membership, member order, scalar
reconciliation order and both fair cursors. Different-binding active work,
watched/retained/non-cache targets and batch reconciliation remain barriers.
Partial tails retain their original positions for the next eligible group;
ordinary waiting-target and scalar-rollback calls omit the membership hint.
This is internal transport grouping, not a new command, storage revision,
budget or selection policy.

The observing/accounting owner must persist the validated next-eligible query
time in bounded metadata before another attempt. Restart, another PR number
or an update cannot clear provider backoff. REST may continue across a GraphQL
primary-limit reset when independently available, but not bypass a shared
secondary limit. This governs the selected owner's requests, not every other
application using the same account. Do not introduce a global quota service
or another polling loop.

## Serial plan

- [x] Deliver the native provider, typed batch codec, strict CLI and additive
  capability with focused source controls; leave existing callers unchanged.
- [x] Deliver optional batch acquisition in the existing observer and standalone
  configuration owners, including durable backoff and actual serialization/
  projection/replay controls. Keep scalar defaults and old/new refusal honest.
- [x] Qualify normal release and explicitly authorized consumer adoption
  separately from source completion. Measure serving cost, timing, current
  coverage and unaffected provider behavior before claiming operational gains.

## Validation plan

- [x] Exercise fixed query/variable construction and the actual transport/
  credential boundary: no raw query or mutation input, wrong-target access,
  credential disclosure, automatic retry or budget reset.
- [x] Cover multi-PR results, missing/duplicate/foreign PRs, scoped/unscoped
  GraphQL errors, pagination and candidate changes, numeric review provenance,
  REST check/review equivalence, capture limits and expiry.
- [x] Exercise cost/quota/backoff decoding and owner persistence across
  restart, another PR, interrupted reads and clock/reset evidence; retain
  independent primary-resource versus shared-secondary-limit semantics.
- [x] Cover new/new, old-caller/new-provider and selected-new-caller/old-provider
  parsing, omission/default behavior, supported rollback and explicit refusal.
- [x] Use actual existing observer selection/projection/replay controls for
  mixed bindings, partial results, unchanged observations, withdrawal, fair
  cursor progress, stop/deadline and joined cleanup.
- [x] Compare scalar and batch work counts on synthetic populations. Keep
  required unit CI focused; native cold/warm timing and provider/serving proof
  belong to separately selected bounded qualification.

No source result closes the full parent effort or grants runtime adoption,
repository mutation or another owner's resource authority.

## Selected-prefix local refusal refinement

A selected native prefix may enforce an independent local HTTP allowance before
starting the native batch query. Its known local denial is not provider
throttling or an unknown launched outcome. The same version-1 envelope can
report `owner-prelaunch-refused` only with every member unavailable, absent
quota/backoff and zero acquisition/attempt/point counts. Contradictions refuse;
ordinary failures with zero counters remain unresolved.

The executing reader advertises the separately selected
`agent-worktrees.pr-snapshot-batch-refusal/v1` API. A prefix producer qualifies
that receiver before emitting the extension; older native/scalar producers and
the durable state layout remain unchanged. The existing accounting owner keeps
its charge, natural eligibility and uncertain history. No local allowance is
relabeled as a provider secondary limit, and no new ledger or poller is added.

## Proposed explicit unresolved-query recovery

**Agent-recommended contract accepted in #14379; optional source implementation
is undergoing validation and review. Release, installation and live adoption
remain open.** An interrupted
native observation can leave query admission fenced after the original result
or cleanup receipt is lost. Preserve that uncertainty rather than infer an
unsent or completed operation from elapsed time, missing metrics or a later
process snapshot. The existing default remains fenced, including after restart
and scalar rollback.

An embedding owner may explicitly authorize future bounded observations despite
retained legacy uncertainty. That is a deliberate recovery-policy selection,
not proof that the original query completed, a timer, or authority a new API
grants itself. The proposed source-only recovery operation composes the existing
replay transaction and standalone writer lease:

- Require actual graceful withdrawal/join of the current foreground and its
  owned native scopes, followed by the existing exclusive service-writer lease
  and finite lifecycle/current-authority checkpoints. These establish current
  quiescence, never a retroactive receipt for the legacy query. An unsettled
  current owner refuses; no force cleanup or replacement controller is added.
- Bind a stable recovery identity to the original account/API scope and
  expected pending query identity. Recheck that fence inside the mutation
  transaction. A different pending operation, backward clock, unknown input or
  unselected policy refuses instead of clearing unrelated work.
- Retain the original pending identity, observation time and backoff fields in
  bounded recovery metadata with an explicit **outcome unknown** disposition.
  Remove only its active admission fence through that supported transition.
  Never manufacture an original completion, no-send or cleanup join. External
  accounting records and conservative charges remain with their original owner,
  unchanged and unrefunded.
- Keep fresh/default provisioning on the existing version-1 batch layout.
  An explicit recovery transition atomically adopts a compatible version-2
  batch layout and records its disposition in the same ReplayStore envelope,
  not a second journal or cache. Bound retained recovery records and refuse at
  capacity; do not prune unresolved history to admit more recovery.
- A new reader supports both layouts; an older reader refuses adopted
  version-2 metadata without rewriting it. Declare actual executing recovery
  support separately from package versions before an optional adopter invokes
  it. Existing scalar/batch invocation grammars and default call shapes remain
  unchanged; compatible rollback retains the new metadata reader.
- Read back an accepted original recovery identity after a lost response,
  without another transition or provider call. A newer pending query is an
  independent fence and must not be cleared by replaying that earlier recovery
  selection.
- The transition acquires no credential and sends no provider request. Later
  normal observations obtain new admission identities through the existing
  query-only native owner and retain every original population, fairness,
  concurrency, deadline, request/capture and backoff constraint. A new unknown
  result fences again; there is no automatic clear-and-retry loop.

### Recovery delivery and validation

Review this contract before implementation. Then deliver the optional core
operation and existing standalone lifecycle composition before migrating an
explicit adopter. Review, release, actual executing support, owner-policy
selection, graceful transition and serving qualification remain distinct.
Neither source acceptance nor recovery alone closes #14306 or #6007.

Focused controls must cover unchanged version-1 defaults; strict old/new reader
behavior; preservation of original facts, replay and uncertainty; wrong scope
or changed pending identity; active-writer exclusion; interrupted/expired
transitions; lost committed responses and idempotent readback; backward clocks;
bounded metadata capacity; and subsequent valid, throttled or unknown query
outcomes. Exercise the actual existing writer-lease/drain seam with isolated
fixtures. Do not substitute an arbitrary minimum query duration or fabricated
old receipt for the missing evidence. Native/installed/provider qualification
stays outside the focused unit gate.

The source implementation is documented in the
[owner recovery API](../../../plugins/agent-pull-requests/docs/snapshot-batches.md#explicit-owner-recovery-api).
It reuses the actual replay transaction and standalone writer lease; the
embedding supervisor supplies proof of current graceful drain. No recovery CLI,
HTTP mutation or automatic startup action is added. Source acceptance (S)
requires ordinary review/merge; it cannot stand in for promoted release (R),
executing-runtime/supervisor qualification (I), the authorized exact-fence
transition or fresh provider-backed membership and fairness (L).

## Proposed App-free check identity

**Agent-recommended; review before implementation.** The released query reads
checks through the PR's `statusCheckRollup` and selects each run's latest
`(checkSuite.app.id, name)` by start time. During authorized adoption, the
fixed query failed with an organization SAML-enforcement authorization error
whose path ended at `checkSuite.app`. The response did not identify the
organization; the credential already held repository scopes.
Snapshot observation is scoped to one selected repository. It must not depend
on another organization's access policy, enumerate organizations or require
organization sign-on. The consumer therefore remains on scalar snapshots.

Read-only measurements on this repository's 84 open PRs (2026-12-09) show the
App key is also the wrong identity, not just an inaccessible one:

- The PR rollup omits check suites created by `workflow_dispatch` and `dynamic`
  events, while the scalar REST commit check-runs read includes them. Taking
  every rollup run reproduced scalar normalized facts for 79 of 83 comparable
  PRs; two differences were dispatch-only failures and two were transient.
- The current cross-suite `(App, name)` selection reproduced scalar facts for
  only 56 of 83. It drops older same-named runs from other suites that the
  REST `latest` filter still returns, so it would diverge even with App access.
- The commit's `checkSuites`, each with
  `checkRuns(filterBy: {checkType: LATEST})`, returned exactly the scalar
  check-run IDs and identical normalized facts for all 84 PRs, without any App
  field. Head commits had at most 15 suites (median 6); the largest suite had
  81 latest runs.

Replace only the batch check selection:

- Read check runs through the head commit's `checkSuites` pages, each with
  `LATEST` check runs and the existing run fields. Request the suite `id` for
  continuation identity only. Do not request `app`, installation, owner or any
  organization field, and add no App-, name- or time-based selection. Every
  run ID must appear once per member; a duplicate invalidates that member.
- Read legacy statuses from bounded status-rollup context pages, selecting only
  `StatusContext` fields until the rollup's `statusContextCount` is met, and keep
  the existing newest-first, case-insensitive context selection. The commit
  `status` list is unpaginated and cannot meet the node bound. Qualify it
  against the REST combined-status read rather than assuming field equivalence.
- A member's check cursor addresses either its next suite page or a
  continuation of one suite's runs. A continuation must return the expected
  suite ID. Suite or run overflow remains incomplete until finished within the
  original whole-operation budget, never a truncated complete result.
- Select suite page size and member cap so the worst-case template fanout stays
  within 8,192 nodes and expected primary cost stays one point. Eight suites of
  50 runs plus one 100-context status page keep ten members at 7,090 nodes and
  130 connection requests. The measured population needs at most two suite
  pages per member; two of 511 suites exceed 50 latest runs.
- Keep the version-1 result envelope, normalizer, durable admission, backoff,
  retry and capture semantics. Declare an additive executing capability for
  the new check identity. A selected caller requires it and refuses an older
  provider before credential acquisition, without REST fallback or probing.

### Check identity delivery and validation

- [x] Review this proposal before implementation.
- [x] Deliver the native query, decoder and additive capability. Cover
  dispatch/dynamic suites, reruns within and across suites, suite and run
  continuation, changed or foreign suite IDs, duplicate runs, statuses,
  fanout/cost bounds and a static check that no App or organization field is
  requested. Existing scalar behavior and callers remain unchanged.
- [x] Require the capability in the optional caller and keep scalar rollback.
- [x] Qualify release and authorized adoption separately: compare batch and
  scalar facts on the full population, then measure cost and freshness within
  existing limits before claiming L1 progress.

## Journal

### 2026-11-23 - Contract accepted

The canonical plan merged through #14307 as `53a6706b7b` after current-head
Copilot approval and required checks. Implementation begins with native
provider/codec/CLI support; optional observer migration and serving acceptance
remain separate, and #14306/#6007 remain open.

### 2026-11-23 - Native provider expansion

The native `snapshot-batch` command and optional inventory-contract declaration
add the fixed query, typed collection/quota decoder and existing bounded
credential/capture owner. Scalar defaults and all observing consumers remain
unchanged. REST and query check evidence share the same pure normalizer.
Focused controls cover multiple PRs, independent pagination, changing/missing
evidence, numeric review provenance, lifecycle, sanitized transport failures,
primary/secondary backoff, strict neutral-directory parsing and actual
credential/native child boundaries. Cleanup failures retain their canonical
exception rather than becoming successful observations.

The [native operation contract](../../../plugins/agent-worktrees/docs/pr-snapshot-batches.md)
records the result schema and required selected-runtime/binary qualification.
This stateless provider does not implement observer selection, durable backoff,
release qualification or serving adoption. Those Plan/Validation items and both
tracking issues remain open; no operational savings are claimed.

### 2026-11-23 - Native provider accepted

The provider expansion merged through #14320 as `dff0e2176c` after current-head
Copilot approval and required green checks. The final source packet passes
244 focused tests and whole-file strict typing on the Linux and Windows
analysis targets. Review corrections preserve latest native check-run ordering,
elapsed throttle-date hints and rejection of non-JSON constants.

The next slice is optional acquisition in the existing observer and standalone
configuration owners, with durable backoff and actual per-PR projection/replay
controls. Scalar defaults remain unchanged. Both #14306 and #6007 remain open;
source acceptance is not release, installed support or serving qualification.

### 2026-11-23 - Optional caller expansion

The existing observer now has explicitly selected batch acquisition and
account/API admission metadata in ReplayStore's existing atomic envelope.
An unresolved query never becomes an elapsed lease. Validated primary and
shared-secondary holds survive restart and retain distinct REST behavior.
Fresh provisioning, additive writer-excluded adoption and compatible scalar
rollback preserve the ledger; older/unselected readers refuse it.

The [caller contract](../../../plugins/agent-pull-requests/docs/snapshot-batches.md)
records strict executing-core/native support checks, unchanged selection and
per-PR publication, actual joined cleanup and the remaining binary/serving gates.
Synthetic controls use the real scalar serializer, batch decoder, projection
and replay, including fair rotation, partial loss and cancelled registration
replacement. They do not establish installed qualification or operational gains.
The full parent effort and both tracking issues remain open.

The shared native source file retains its GitHub.com web-origin form for
inventory/scalar compatibility. The batch descriptor explicitly declares that
origin-to-fixed-API mapping; an earlier batch provider without it refuses before
acquisition. The standalone host can retain the ledger while rolling individual
repositories back to scalar reads. No adopted hold is removed by that rollback.

### 2026-11-23 - Optional caller accepted

The observer/standalone caller merged through #14338 as `a2bc70892d` after
current-head Copilot approval and required green checks. The final focused
packet passes 357 tests with five existing native-CLI platform/tier skips;
whole-file strict typing passes for twenty-one files on the Python 3.10 Linux
and Windows analysis targets.

Review corrections retain unknown outcomes even in valid failure envelopes,
admit only GitHub.com's declared web/API identity aliases without changing
cache keys, preserve old-core omission, and check the native cutoff through
actual replay-lock/commit contention. Only matching proven-prelaunch
reservations are compensated; opaque SDK timeouts remain unresolved.

Both tracking issues and the full parent effort remain open. The next slice
is normal release, executing-runtime/binary qualification and explicitly
authorized consumer adoption, followed by measured serving coverage and cost.
No source result establishes those facts or enables a provider automatically.

### 2026-12-09 - App-free check identity prepared

The proposal merged through #15913 after current-head Copilot approval and
required checks. The native slice replaces the rollup selection with head-commit
check suites, provider-latest runs and paginated legacy status contexts. It declares
`check_identity: commit-check-suites-latest/v1`, `suite_page_size: 8` and
`run_page_size: 50`.
The query has no App, installation or organization field, and continuations
stay within one operation budget.

A read-only run of the actual query and decoder used the ordinary account
against this repository's 84 open PRs. All 20 queries cost one point each.
All 66 completed members matched the scalar check read exactly. The other 18
needed a second page and became unavailable because candidate evidence changed
between pages, minutes after `dev` moved. GitHub computes mergeability
asynchronously after a base change, and a rerun saw no candidate change; the
changed field was not captured. The decoder now lets `UNKNOWN` mergeability
resolve only while head, base and every other candidate field stay equal; two
different known values still refuse.
Copilot review then found run cursors sharing a slot with suite cursors and an
unpaginated commit status list that could exceed the node bound. The revised
template keeps independent suite, run and status cursors and reads statuses
from bounded status-rollup pages. A second read-only run of the revised query
covered all 85 open PRs in 17 queries, each costing one point. All 85 members
matched the scalar check read exactly; one `UNKNOWN` mergeability resolved to
a known value between pages.
This is source qualification, not release, caller selection or L1 evidence.

### 2026-12-09 - Native check identity accepted; caller requirement prepared

The native provider slice merged through #15915 as `815b4530cd` after
current-head Copilot approval and required green checks. The optional caller
slice now requires `check_identity: commit-check-suites-latest/v1` in
`snapshot_batch_native.qualify` and verifies executing Core support for
`CHECK_IDENTITY` when `services/pr` parses a `snapshot_batch` selection.
Older providers and Cores without the App-free check identity refuse passively
before inventory or credential acquisition, with no REST fallback, while
scalar rollback (`snapshot_batch` omitted) and independent `inventory_query`
remain unchanged.

### 2026-12-09 - Caller, deferral fix, promotions and live L1 qualification

The optional caller slice merged through #15933 as `c5434e2486` and promoted
with #15915 onto `main` at `15cb4e5dc2` (#15936, run `48412362195`). Live
adoption in a bounded container (`1` CPU, `1 GiB` RAM, no swap, `64` tasks,
280-request/30-minute rolling allowance, standard OAuth) populated all enrolled
open PRs with zero `forbidden:checks` denials and zero provider backoff, while
exposing a cursor/error defect when tail batches hit `owner-prelaunch-refused`
under the rolling allowance.

PR #15941 (`464a60f05b`) fixed that defect in `agent-pull-requests`: proven
prelaunch deferrals now share cycle-owned `deferred_scopes`, keep same-scope
scalar bindings eligible under GraphQL-primary holds, preserve cached facts
and error status, and track per-scope deferred resume positions without
starving unrelated scopes beyond the 32-member or four-reconcile windows. It
promoted onto `main` at `18ea04f268` (#15944, run `48449376388`).

Authorized live qualification of `18ea04f268` verified:

- **Coverage & errors:** `complete` two-page compact inventory and batched
  snapshots across all 84 enrolled open GitHub PRs with zero errors
  (`errors: {'': 84}`, zero `snapshot_unavailable`, zero `forbidden:checks`,
  zero provider backoff, `pending: null`); all 81 pre-existing members carried
  fresh batched facts while three just-opened PRs queued cleanly for the next
  cycle. Live batch-vs-scalar checks matched across 7/7 sampled PRs (`diffs: 0`).
- **Cost, timing & unaffected provider fairness:** batches completed in
  3.9–10.7s within `250/280` rolling 30-minute charges (including 61 retained
  historical unjoined requests); an independent Gitea target progressed in
  every cycle (`1/1` fresh, zero errors); runtime footprint stayed at `0.10%`
  CPU, `122 MiB / 1 GiB` RAM and `15 / 64` tasks.
- **Recovery & restart continuity:** a pre-reboot unresolved fence was
  reconciled through the qualified container-owner recovery transition
  (`outcome-unknown` retained, zero history/charge loss), and a subsequent
  graceful container upgrade (prior exit `0`, no OOM) preserved the durable
  ledger and resumed cleanly.

The standalone batch plan items here are complete; the broader parent effort
(L2–L8) and tracking issues remain open.
