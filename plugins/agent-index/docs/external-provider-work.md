# External Provider Work Observations

The [external connector](architecture.md) can report optional child-process
HTTP and parsed-record observations without changing acquisition behavior.
They supplement [round work counts](work-counts.md), not source coverage,
checkpoint, deletion or commit authority. No provider gains this capability
merely by installing a newer engine.

## Executing declaration and reply

An eligible provider adds `work_observation_versions: [1]` to its existing
`source_delta` declaration and scope echoes. Version 1 requires the existing
valid delta-v1 family/account/target scope. It does not imply hints or pages.
The same existing metadata/acquisition reply can carry:

```json
{
  "work_observation": {
    "version": 1,
    "http": null,
    "http_by_purpose": {},
    "acquisition_by_source": {}
  }
}
```

Non-null `http` and each purpose entry have exactly the existing six
`HttpCounts` fields. Purpose keys use the existing closed vocabulary and each
field's purpose sum must equal its aggregate. Parsed-record source entries
have exactly the existing three `AcquisitionCounts` fields, keyed by the
executing family or canonical children. Foreign families, URL-shaped keys and
control characters refuse. The schema adds no endpoint/account label fields.

Counters are strict integers, excluding booleans, floats and strings, from zero
through `2**53 - 1`. The complete field's compact UTF-8 JSON representation
(`ensure_ascii=False`, compact separators) must fit 65,536 bytes. The receiver
checks its parsed field's compact encoding; this is not a pre-decode bound on
the existing raw stdout buffer, formatting whitespace, backend allocation or
aggregate round memory.

Missing, future-only or malformed diagnostic support is unavailable. Invalid
diagnostics do not change a valid acquisition into an indexing failure or
relax any correctness-bearing source/hint declaration. Original malformed
JSON, timeout, nonzero exit, scope and incomplete-acquisition errors keep their
existing behavior. No failed acquisition is retried to obtain diagnostics.

## Report through the existing measurement owner

An explicit provider can capture its existing direct owners:

```python
from agent_index.indexing.work_counts import measure_work
from agent_index.sources.provider_observations import snapshot_work_observation

with measure_work() as counts:
    response = handle_existing_command()
observation = snapshot_work_observation(counts, actual_canonical_family)
if observation is not None:
    response["work_observation"] = observation
```

The handler retains its actual scope declaration and ordinary error/output
policy. The snapshot helper exports only current shared HTTP/purpose and
parsed-record counters; it returns `None` for invalid diagnostics rather than
inventing a zero. It does not scrape another process, re-read content or make
requests. Nested external observations are not flattened into direct counters.
Fatal commands retain their existing failure behavior.

Null HTTP means unobserved, not zero traffic. Explicit zero counters represent
an observed boundary with zero corresponding work. Missing parsed-source
entries are unobserved; an explicit zero entry can represent an empty page at
a participating parser. Request purposes are not exclusive payload contents,
and record counts are not unique identities or admitted documents.

## Caller composition and availability

Within an active measured invocation, `work_counts.external_by_source` records
each requested provider source separately. The key is the source passed to
`CliSourceConnector`, not a new account/endpoint identity or an engine alias.
Its entry contains:

| Fields | Meaning |
|--------|---------|
| `calls_attempted`, `calls_reported`, `calls_unavailable` | Attempted provider invocations, accepted diagnostic replies and unavailable observations. An attempt is not proof of a successful process spawn or acquisition. |
| `http_observed_calls`, `http_unobserved_calls` | Calls with accepted HTTP aggregates versus unavailable/unobserved HTTP. A valid reply with null HTTP remains unobserved. |
| `http`, `http_by_purpose` | Sums of accepted observed child counters only. Existing in-process HTTP counters are unchanged and never silently combined with these. |
| `acquisition_by_source`, `acquisition_observed_calls` | Accepted parsed-record sums and the number of calls observing each canonical source. Missing keys remain unobserved, not zero. |
| `unavailable_causes` | Closed, content-free `unsupported`, `scope`, `missing`, `invalid`, `overflow` and `failed` counts. No arbitrary error, endpoint or account labels. |

The first accepted observation binds its actual executing scope for that
requested source in this invocation. Later changed scope is unavailable;
those identities are not copied into the serialized result. Aggregate
overflow is atomic: previous valid counters remain, the new call becomes
unavailable, and nothing is wrapped, clamped or partially merged.

The initial qualifying metadata call can report while inside measurement.
A direct acquisition before metadata negotiation remains supported but has
unavailable diagnostics; no extra probe is added. Reusing cached metadata
does not replay its counters. Calls outside a measured invocation do not
buffer observations for a later round. Retained acquisition units contribute
no new provider counters without a physical provider call. Fresh retry and
nested scopes count only their own executed work.

An empty external map is not proof that no provider work happened outside
that scope. Available sums can cover only part of a round; inspect call and
channel availability before drawing conclusions. Fatal outer failures return
no new successful result snapshot. This is not exactly-once lifetime or
physical-I/O accounting, or independent proof of a provider's honesty.

## Compatibility, qualification and performance

There are no new CLI flags, verbs, stdin forms, preflight RPCs, helper processes,
network calls, registry entries or journals. Old readers ignore the additive
fields; new readers report unavailable observations from old/rolled-back
providers. Unknown CLI syntax still refuses. Source and recovery identities
and all acquisition admission checks are unchanged.

Five actor-free controls in
`tools/promotion_unit_tests/test_external_provider_work.py` cover schema,
exact compact-byte bounds, actual scope, presence, atomic overflow and
invocation isolation. Actual child-process and native-store qualification are
explicit:

```sh
tools/run-tests agent-index --test-file tests/test_provider_work.py --test-file tests/test_provider_work_integration.py --allow-explicit-tiers
```

Those synthetic providers use the actual shared HTTP owner over an independent
mock transport audit. They cover retries/error bytes, metadata caching,
old/new forms, malformed diagnostics, failure/cancellation and fresh native
resume without recounting an acknowledged unit. Helper imports also preserve
the lightweight provider path without loading storage/model runtimes.
Native Windows, representative remote providers and production adoption are
not qualified by those controls.

Codec/validation/aggregation is synchronous and proportional to the bounded
field and observed counter keys. It adds no blocking transport or per-event
process. Functional tests and timeout limits are not latency measurements;
native cold/warm latency, whole-operation CPU/memory, broader scale and
provider-specific adoption retain separate acceptance.

## See also

- [Work-count semantics](work-counts.md)
- [External hint contract](external-provider-hints.md)
- [Architecture](architecture.md)
- [Performance measurement](../../../docs/patterns/performance-measurement.md)
