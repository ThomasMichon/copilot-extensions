# Optional native GitHub observation queries

The existing unfiltered continuing repository observer can select
[`agent-worktrees.pr-snapshot-batch/v1`](../../agent-worktrees/docs/pr-snapshot-batches.md).
This changes acquisition only. The existing inventory/member/departure
selection, per-PR projection/replay, writer lease and joined drain remain the
owners. No other poller, credential issuer or quota service is introduced.
The same observer can independently select
[compact repository inventory](../../agent-worktrees/docs/compact-github-inventory.md)
without selecting batch snapshots.

## Explicit selection

In the standalone [local profile](../../../services/pr/LOCAL.md), set the
top-level `github_snapshot_batches` to `true`. For each selected repository,
add `"snapshot_batch": "agent-worktrees.pr-snapshot-batch/v1"` to its existing
repository entry. That identity retains its existing GitHub.com web-origin or
API-base spelling (`https://github.com` or `https://api.github.com`), without
re-keying the cache. Retain the existing attributed prefix and typed
per-request `credential_command`. The shared native `source_config` keeps its
explicit GitHub web-origin binding, `api_base: https://github.com`, as required
by the existing inventory/scalar routes. The optional batch command maps that
declared origin to its fixed `https://api.github.com/graphql` destination.
Other providers and the filtered profile cannot select this operation.
Omitting both fields preserves scalar defaults and the old core call shape.
Selecting only the metadata owner is supported for scalar rollback.

The actual executing PR core must expose the binding and storage APIs. The
repository boundary recognizes only the declared GitHub.com web/API aliases
as the same backend; provider, repository, PR and all foreign-host checks remain.
Native envelopes retain their original endpoint spelling. This admits real
web-origin inventory/scalar results alongside fixed-API batch results without
rewriting raw evidence or changing the configured cache key.

The existing passive native inventory declaration must advertise the compatible
batch protocol, App-free check identity (`check_identity:
commit-check-suites-latest/v1`), shared web-origin configuration support, fixed
command/endpoint, query-only effects and bounded members/requests/nodes/capture.
An absent/incompatible declaration refuses before inventory or query acquisition;
no speculative command probe or scalar fallback occurs. The standalone host also
checks executing core support for `snapshot_batch_native.CHECK_IDENTITY` when
`snapshot_batch` is selected, while keeping scalar rollback (`snapshot_batch`
omitted) independent. The native contract separately requires curl/TLS binary
qualification; source tests and a descriptor do not establish that proof.

Python embeddings select `ReplayStore(..., repository_cache=True,
repository_continuing=True, github_snapshot_batches=True)` and the corresponding
`NativeObservationBinding(..., snapshot_batch=...)`. They retain their
existing lifecycle and authority callbacks.

### Compact inventory with independent snapshot selection

Set `"inventory_query": "agent-worktrees.pr-inventory-query/v1"` on an
unfiltered GitHub.com repository entry, or select the same keyword on
`NativeObservationBinding`. The top-level `github_snapshot_batches: true`
metadata owner is required even when `snapshot_batch` is omitted and all
snapshots remain scalar. The existing passive inventory declaration must
advertise `compact-v1` with its fixed query, endpoint and bounds; an older Core
or provider refuses the selected option before provider acquisition.
Omitting `inventory_query` preserves the REST inventory invocation and envelope.

The reader requests at most four pages of 50 open PR numbers, 200 members,
60 seconds and 1 MiB per response, without changing the existing cycle deadline.
It validates repository identity, membership, completion and query-accounting
evidence before applying the existing inventory projection. Partial inventory
retains earlier members; complete inventory is not evidence that every member's
snapshot is fresh.

Inventory queries use the same account/API admission row as snapshot queries.
The pending marker commits before native acquisition, and validated backoff
commits before it clears. A malformed result, uncertain later send or delayed
native cleanup retains the original unresolved identity, even when earlier
pages supplied valid membership. A primary-only hold still permits eligible
scalar snapshots; shared-secondary holds and unresolved admissions do not.
There is no speculative query or automatic REST fallback.

A trusted prefix may emit a known-unsent result only after qualifying
`inventory_query_native.PREFIX_REFUSAL_PROTOCOL =
"agent-worktrees.pr-inventory-query-refusal/v1"`. It uses the compact envelope
with `outcome: unavailable`, `error: owner-prelaunch-refused`, empty numbers,
zero pages/acquisition/attempt/point counters and absent total/quota/backoff.
This clears only its current reservation, not accounting charges or prior
provider holds. All other failures retain normal uncertainty rules.

### Snapshot packing

Only already-selected targets of the exact same immutable native
binding share a batch, at most ten PRs. Unwatched active cache members may pack
across intervening scalar cache reconciliation reads. Member order and scalar
reconciliation order remain intact, including partial batch tails; transport
packing does not change the selected set or either fair cursor. Different-binding
active members, watched or retained targets, non-cache targets and batch
reconciliation groups are barriers. Ordinary waiting-target calls retain adjacent
grouping. Accounts, repositories, credentials,
providers and prefixes never mix. The existing native concurrency ceiling
bounds pending operations; operations for the same GitHub account/API serialize
so their throttle result is durable before another starts. This can lower
concurrency, never raise it. All groups retain the original cycle deadline;
pagination does not renew it.

## Durable backoff and interrupted reads

The existing ReplayStore envelope adds `github_snapshot_batches_version: 1`
and bounded account/API admission metadata under `github_snapshot_batches`.
Its existing kernel lock and atomic document commit retain pending operation
identity, validated primary/shared-secondary deadlines and last clock evidence.
At most 64 account/API rows are retained; capacity refuses rather than evicting
a hold when configuration changes.

A pending marker commits **before** native query invocation. Validated response
backoff commits before the marker clears and before another query can start.
Local PR-range and exhausted-budget refusal occurs before that reservation.
A group serialized late in a cycle inherits the remaining cycle deadline, so a
query is refused unless at least `MINIMUM_QUERY_SECONDS` (25) of execution
budget and a two-second native startup/result margin remain. The cutoff is
checked before reservation and again inside the admission transaction after
any lock contention. After reservation, the child query budget is recomputed
from the remaining time without changing the enclosing wall or cleanup
deadline. If the reservation consumed the minimum budget, it is settled as
proven prelaunch rather than starting a query. Refused groups are retried by a
later cycle.
The existing absolute native execution budget includes settlement/publication
margin; time spent waiting for admission does not renew the child deadline.
The native cutoff is checked inside the replay transaction, including after
lock contention. A reservation that crosses that cutoff during commit, or
receives the local command boundary's explicit prelaunch refusal, is cleared
only by its still-prelaunch caller and original operation ID. Backoff and
other operations remain untouched. Opaque SDK timeouts are not proof that no
child launched and retain unresolved admission.

The observer emits `GitHub snapshot batch: stage=...` diagnostics for
`native-process` failures (including child timeout and delayed cleanup),
`native-result` failures (nonzero exit, invalid envelope, or a validated but
inconclusive result), and unconfirmed `settlement`. Inconclusive results may
include bounded counts of attempts, credential acquisitions, and validated
primary points. These are local observations, not raw provider output or
proof that a query did or did not reach GitHub. Use the existing recovery
procedure; the diagnostic is never authority to clear a fence.

When the native batch command proves no query in the batch reached HTTP
transport (for example, pre-send credential acquisition failed before invoking
`curl`), it reports `stop_reason: "no-query-launched"` with
`query_attempts == 1`, `credential_acquisitions` in `{0, 1}`,
`validated_primary_points == 0`, absent `quota`/`backoff`/`read_deferral`, and
every member `unavailable`. This settles only the current proven-unsent query
reservation (preserving prior holds and applying normal local read-failure
backoff) without recording an `outcome-unknown` fence; any contradictory
evidence or post-launch transport error (`credential-or-transport-unavailable`)
remains unresolved.

A trusted selected prefix can report `owner-prelaunch-refused` in the same
version-1 result envelope when its local allowance or admission prevents the
native query operation from starting. Every member must be unavailable with
no snapshot, all acquisition/attempt/point counters must be zero, and quota
and provider backoff must be absent. Contradictory evidence refuses; an ordinary
failure with zero counters remains unresolved. This settles only the current
proven-unsent query reservation, never an existing provider hold or an owner's
accounting charge. Because no provider read was attempted, a proven prelaunch
deferral (`owner-prelaunch-refused`, launch-floor cutoff, or withheld
admission) stops dispatching further batch-query groups for that scope for the
rest of the current cycle (shared across watched and repository passes, while
leaving eligible scalar bindings on the same account/API scope intact),
preserves previously cached facts and error status for those deferred
members, and records per-scope deferred resume targets while allowing unrelated
scopes to advance past the 32-member and four-reconcile selection windows.

The executing reader exposes
`snapshot_batch_native.PREFIX_REFUSAL_PROTOCOL =
"agent-worktrees.pr-snapshot-batch-refusal/v1"`. A prefix producer must qualify
that receiver support before selecting this response extension. Older scalar
and native batch producers retain their existing envelope/default behavior.
Local HTTP allowance denial is not relabeled as GitHub secondary throttling;
the existing accounting owner remains responsible for that durable allowance.
GraphQL primary backoff blocks queries but permits independently available
scalar REST snapshots and inventory. Shared-secondary backoff blocks both.
Another PR, repository, credential reference, restart or compatible update does
not reset account/API backoff. A backward clock cannot make retained evidence
eligible.

An interrupted, expired, malformed or undecodable native read leaves the
original pending marker unresolved. A valid native failure envelope with an
unknown transport/provider outcome does too: a last earlier quota sample or
the absence of a backoff field cannot establish the latest send's outcome.
Completed independent members may still publish their already-valid facts.
An unresolved operation blocks further provider acquisition for
that account/API. By default it is not a timed lease: elapsed time is not proof
of the provider's unknown throttle result or native settlement, and there is no
automatic clearing command. Preserve
the original state and custody for explicit owner-led reconciliation; do not
strip the marker, select a different label/root, or retry scalar reads to
bypass it. Other accounts/providers remain independent.

### Optional bounded cooldown recovery of stale pending fences

Owners that want a single transient read blip (timeout, network reset, or
truncated transport response) to recover without manual intervention may opt in
by setting `stale_pending_cooldown_seconds` (an integer from `60` to `86400`)
on `ReplayStore` or in the standalone local profile alongside
`github_snapshot_batches: true`. Omission preserves strict manual-only fencing.

When selected, `BatchAdmission` reuses its existing admission transactions
(`allowed_with_stale_check()` and `begin()`) to check stale-pending eligibility
with zero extra replay-owner transactions on healthy, backoff, pre-cooldown, or
capacity-exhausted polls. Once a scope's `pending` marker has aged at least
`stale_pending_cooldown_seconds` past `observed_at` (never under a backward
clock), the atomic transition:
- records the unresolved fence in `recoveries` with `disposition: "outcome-unknown"`
  (selecting metadata version 2; when the active ledger reaches
  `MAX_RECOVERIES` (64), automatically archives the full active ledger into the
  next immutable generation file outside the shared replay lock before
  recording the new receipt. Once `MAX_ARCHIVE_GENERATIONS` (64) archived
  generations exist, advances a bounded sliding window of the newest
  `MAX_ARCHIVE_GENERATIONS` committed generations in `watch-replay.json` and
  prunes superseded older archive files only after commit, so neither active
  ledger capacity nor archive capacity ever requires manual intervention;
  missing or tampered committed archives in the retained window still fail
  closed),
- never shortens existing `primary_until`/`secondary_until` holds or refunds
  external request allowances, and
- sets an explicit conservative `secondary_until` backoff window (60 seconds by
  default) before re-probing, so the recovery cycle itself remains withheld until
  that backoff elapses.

Repeated interrupted or ambiguous sends can consume all 64 active receipts.
Proven-unsent results do not consume a receipt. New native query admissions
reserve the remaining receipt headroom for existing pending scopes in the same
replay transaction. This does not gate independent scalar reads. At capacity,
an idle ledger can still admit one query; other scopes cannot create more
pending fences while the full active ledger holds that query. Competing-scope
refusal launches no native query, changes no receipt or cooldown, and has no
promised retry time. Once the pending query itself ages past
`stale_pending_cooldown_seconds`, automatic stale-pending recovery archives the
full active ledger into the next monotonically numbered immutable generation
(sliding the `MAX_ARCHIVE_GENERATIONS` window and pruning superseded older
files post-commit when full), freeing active receipt slots after the
post-recovery backoff without manual intervention.

## Explicit owner recovery API

The opt-in Python API `snapshot_batch_recovery` implements
`agent-pull-requests.snapshot-query-recovery/v1`. This is a policy transition
for future observation, not proof that the original query was unsent,
completed or joined. The embedding owner must have authority to accept
retained uncertainty and must gracefully withdraw and join its current
foreground/native scopes first. A vacant writer lock is not that proof.

Construct `RecoverySelection(key, pending, recovery_id, "retain-unknown")`
with the original 64-hex account/API scope, original 32-hex pending operation
and a newly chosen stable 32-hex recovery identity. Call `recover(store,
selection, lifecycle_checkpoint=..., expires_at=...)` only under the
embedding owner's current lifecycle authority. The callback must refuse when
that authority or its joined-current-owner condition no longer holds; it is
checked within the existing ReplayStore transaction, including before commit.
The exact original scope and pending fence must still match at mutation time.

The atomic transition selects metadata version 2. It retains the old pending
identity, original clock/backoff fields, recovery identity and recording time
with disposition `outcome-unknown`, then clears only the selected current
admission fence. Existing backoff never shortens; backward clocks, expiry,
withdrawn lifecycle authority and mismatched fences refuse. Replay identities,
other scopes and external accounting are unchanged. At most 64 recovery
records are retained without eviction or expiry; capacity exhaustion refuses.
New queries and their unknown outcomes/backoff remain independent.

If a response is lost, call `read_recovery(store, selection,
expires_at=...)` with the **original complete selection**. It reads without
writing, even after another query becomes pending. Reusing an accepted recovery
identity for another transition refuses rather than replaying mutation.

When the active `recoveries` ledger is full (`MAX_RECOVERIES = 64`), callers may
pass `archive_full_history=True` to `recover(...)` to archive the full active
ledger into immutable numbered generation files before recording the new
`outcome-unknown` receipt:
- Generation 1 uses `snapshot-query-recoveries.json` (retaining `version == 2`
  for backward compatibility with legacy single-archive readers).
- Generations `2..MAX_ARCHIVE_GENERATIONS` (`64`) use
  `snapshot-query-recoveries.<N>.json`, published atomically without clobbering
  any prior generation file, and advance `watch-replay.json` to `version == 3`
  with a replay-committed `archived_generations` SHA-256 manifest so missing or
  swapped archives fail closed and older v2-only runtimes refuse rather than
  silently missing archived receipts.
- Interrupted replacements (archive written before `watch-replay.json` updates)
  are detected by exact full-ledger equality against the newest generation and
  reused cleanly on retry, including at `MAX_ARCHIVE_GENERATIONS`; partial
  overlap, duplicate IDs/fences across generations, missing committed
  generations, or malformed archive filenames fail closed.

The standalone adapter `agent_pull_requests_service.snapshot_batch_transition`
exposes `recovery_contract()`, `archive_generations_contract()`, `recover(config, selection,
owner_checkpoint=..., expires_at=...)` and matching `read_recovery`. It checks
the executing Core capability, configured GitHub scope and existing owner
volume, and holds the original service writer lease on its existing inode.
Its embedding supervisor supplies the actual graceful-drain checkpoint.
There is deliberately no command-line or HTTP recovery endpoint that could
substitute lease vacancy for joined drain. Release, installation, supervisor
adoption and live recovery each remain separate qualification gates.

## Provision, adoption and rollback

Fresh explicitly selected provisioning creates the extension. An existing
compatible local owner requires the additive transition:

```text
agent-pull-requests-service adopt-snapshot-batches --config /run/config/pr-cache.json
```

The command uses the existing service writer lease and refuses a live writer.
It does not stop a process, acquire provider credentials, replace the volume,
change replay identities or delete state. Actual service withdrawal and
replacement remain with their lifecycle owner and required effect authority.
Existing compatible activity metadata is preserved, not simultaneously
migrated.

For scalar rollback on a compatible new reader, omit each repository's
`snapshot_batch` field while retaining `github_snapshot_batches: true`.
For REST inventory as well, omit `inventory_query`; keep the same metadata owner.
The same ledger then still fences shared-secondary and unresolved admissions,
while REST may operate through a primary-only hold. Removing the metadata
selection or using an older reader refuses the adopted envelope without
rewriting it. Retain the compatible state/reader; no downgrade/reset is implied.
After recovery selects version 2, a version-1-only batch reader also refuses
without rewriting. Fresh provisioning and ordinary version-1 adoption remain
unchanged until an explicit recovery transition.

## Evidence and limits

The caller strictly binds every result to requested PR/provider/API/repository,
validates quota/backoff and collection completeness, and passes complete
members through the existing scalar snapshot decoder and per-PR publication.
Unavailable members retain prior facts and cannot manufacture terminal events,
replace a cancelled registration or revive withdrawn interest. Actual executor
join, not cancellation or a result flag, proves owned native work has returned.

Synthetic controls cross the actual native scalar serializer, batch decoder,
repository projection and watch replay. They compare 32 selected PRs with four
bounded native batch operations rather than 32 scalar operations, without
claiming a measured HTTP count, point saving, cold/warm timing or serving
coverage. Release, binary qualification and authorized installed adoption remain
separate gates.
