# External Provider Work Observations

Parent: [Incremental Indexing Delta Pipeline](README.md).
Claim: [#14979](https://github.com/ThomasMichon/copilot-extensions/issues/14979).

**Reviewed proposal with a bounded source realization.** The existing
[work-count contract](../../../plugins/agent-index/docs/work-counts.md)
correctly leaves external-provider acquisition unmeasured. An external
connector executes HTTP and parser work in another process; its existing
execution-local counters do not enter the caller's measurement scope.
This proposal closes that diagnostic transport gap, not provider coverage,
source completeness or the remaining scale matrix.

## Owners and unchanged behavior

Reuse `WorkCounts`, `HttpCounts`, `AcquisitionCounts`, the selected external
connector and its existing child-process boundary. No exporter, daemon,
network request, preflight process, queue, recovery journal or source identity
is added. The existing provider owns backend HTTP/parser instrumentation.
Standalone packaging and service lifecycle remain with #5768.

Observations never authorize a source delta, tombstone, checkpoint, retained
replay, cache hit or committed application. Existing ordinary, snapshot and
hinted acquisition validation remains authoritative. Old providers keep their
current behavior and missing observations remain unavailable, not zero.

## Additive declaration and reply

An eligible executing provider can advertise optional
`work_observation_versions: [1]` beside its existing `source_delta` capability
arrays. This is diagnostic support, not another acquisition capability.
Version 1 requires the existing valid delta-v1 scope declaration; it does not
require hints, pages or a matching package version.

The provider can include an optional `work_observation` object on its existing
metadata and acquisition replies:

```json
{
  "version": 1,
  "http": null,
  "http_by_purpose": {},
  "acquisition_by_source": {}
}
```

Non-null `http` uses exactly the six existing `HttpCounts` fields.
`http_by_purpose` uses the existing closed purpose vocabulary and those same
fields; when HTTP is observed, each field's purpose sum must equal its
aggregate. A null HTTP aggregate and empty purpose map mean unobserved, not
measured zero traffic. Explicit zero counters describe an observed boundary.

`acquisition_by_source` reuses the three existing parsed-record counters.
Keys must be the executing declaration's canonical family or admitted child
families. Missing source entries mean unobserved; an explicit zero entry can
represent a participating parser that returned an empty page. Counts do not
imply distinct identities, complete bodies or accepted acquisition.

The observation must fit **65,536 encoded UTF-8 bytes**. Counters are strict
nonnegative integers, excluding booleans, floats and numeric strings, at most
`2**53 - 1`. Validate the complete object before changing a caller snapshot.
Unknown versions/fields, invalid scope, inconsistent purpose totals or an
overflowing aggregate make that call's observation unavailable. Do not wrap,
clamp or partially merge it. This bounds the observation field, not the
provider's existing full stdout buffer or backend allocation.

Bind acceptance to the actual selected runtime and the existing executing
family/account/target echo, not a caller-supplied label. Do not add credentials,
URLs, bodies, arbitrary labels or another copy of account/endpoint identity to
the observation. No new CLI flag is needed: old readers ignore the additive
reply fields, while the new reader selects support from the executing reply.
Strict unknown-argument rejection remains unchanged.

## Diagnostic failure is not acquisition policy

Parse diagnostic support separately from correctness-bearing delta/hint
declarations. Invalid or unsupported observation support does not relax those
declarations, advertise another acquisition mode or turn a valid acquisition
into an indexing failure. It produces an explicit unavailable observation.
Missing or malformed correctness-bearing fields still fail through their
existing owner.

A nonzero provider exit, timeout, malformed JSON or missing observation cannot
report successful child counters. Keep the existing process/error behavior and
mark that physical call's observation unavailable; do not retry an effectful
acquisition to obtain diagnostics. Earlier valid observations may remain in
the round, explicitly incomplete rather than misrepresented as its total work.
These are provider-reported observations with schema/scope qualification,
not independent proof of a remote provider's honesty.

## Invocation-local composition

Add a separately reported `external_by_source` observation to the caller's
existing `work_counts` result. Do not silently add child counters into the
current in-process `http` or parsed-record totals: their existing meanings and
ownership remain unchanged.

Each configured source's external entry records attempted physical provider
calls, calls with accepted observations and unavailable calls, plus the
accepted counter aggregates above. Retain observed/unobserved call counts per
HTTP channel and observed-call counts for each parsed-record source: accepting
a valid observation with `http: null` does not make that call measured HTTP
zero, or make another call's HTTP sum a complete round total.
Keep unavailable causes in a closed,
non-content-bearing vocabulary. Aggregate overflow preserves prior valid
observations and marks the new call unavailable; it never manufactures a
zero or a passing completeness claim.

Only a physical call inside the active measured invocation contributes.
Cached metadata must not replay its old observation on each property read.
Retained acquisition units contribute no new child acquisition counters when
applied without another provider call. A fresh retry counts only work actually
performed in that retry; no lifetime or exactly-once crash accounting is
claimed. Nested measurements remain isolated, and calls outside a measured
invocation do not leave a deferred counter buffer to charge to a later run.

A provider snapshots its existing measurement scope around the owning command;
it must not scrape another process, re-read content or make requests just to
populate counters. Fatal failure retains existing command semantics. Whether
an acquisition is admitted and whether its diagnostics are available remain
separate decisions.

## Compatibility, rollout and acceptance

Expand an explicit provider's optional observations first, qualify the generic
receiver, then opt individual consumers into reporting the new result field.
Existing providers and readers remain supported; removing the capability or
rolling a provider back restores explicit unavailable observations without an
ordinary/full acquisition fallback.

- [x] Qualify the exact declaration/reply codec, byte and numeric bounds,
      actual scope, unavailable/zero distinction and atomic aggregate behavior.
- [x] Keep small actor-free schema/composition/work-count controls in required
      CI; no new process matrix belongs in that packet.
- [x] In an explicit process lane, compare actual child HTTP/parser records
      with returned observations for metadata, ordinary and hinted acquisition.
- [x] Exercise multiple units, metadata caching before/inside measurement,
      retained-unit reuse, retry, malformed output, nonzero exit, timeout and
      nested measurement isolation without diagnostic replay.
- [x] Preserve old/new pairs, unsupported future support and rollback, strict
      CLI parsing, source/recovery hashes and correctness-bearing refusal.
- [x] Keep provider-specific adoption, native cold/warm latency, scale,
      HTTP/body completeness and live migration under their existing owners.

Performance assessment must include synchronous codec/validation/aggregation
cost and representative observation sizes. Functional counts and a timeout
are not latency evidence. Instrumentation must add no blocking transport or
per-event helper process.

## Planning status

The public source and work-count documentation establish the missing boundary;
no private consumer protocol or source patch is needed to demonstrate it.
PR #14981 reviewed this proposal and merged as
`644aaff1c5f0cafd9060a125e6b5ce637fc379f2` after current-head approval and
successful required CI. Both authored document blobs match the squash merge;
guarded source reconciliation retained its recovery ref.

The source realization is documented by the
[provider-owned contract](../../../plugins/agent-index/docs/external-provider-work.md).
Five small cases are enrolled without a process matrix; the explicit
process/native packet covers accepted observations, unavailable failures,
retry bytes, scope, cancellation and fresh resume. Version-1 fields/purposes
are frozen independently of additive in-process counter changes.
Full required CI and a new source review remain delivery gates. A local
five-case promotion receipt was refused because that release packet requires
the complete helper qualification; it is not misreported as a partial pass
or used to weaken the complete required packet. Existing matrix, source-lock,
checkpoint, reader and missing-vector requirements remain open.

## See also

- [Parent Plan and Validation Plan](README.md#plan)
- [Count-based matrix](validation.md)
- [External hint contract](../../../plugins/agent-index/docs/external-provider-hints.md)
- [Service contract evolution](../../../docs/patterns/service-contract-evolution.md)
- [Performance measurement](../../../docs/patterns/performance-measurement.md)
