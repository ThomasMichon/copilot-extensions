# External Provider Change Hints

The [external connector](architecture.md) can negotiate v1 acquisition hints
without changing ordinary deltas, snapshots or provider registration.
`sources.provider_hints` owns the bounded request codec and optional
callables; the existing collector and pending-crawl journal own recovery.
No provider becomes capable merely by installing a newer agent-index.

## Negotiation and invocation

An executing provider's `content-current-commit` response can add these
optional positive-integer arrays to its existing `source_delta` declaration:

```json
{
  "change_hints_versions": [1],
  "hint_acquisition_page_versions": [1]
}
```

Hint v1 requires delta v1. Hinted-page v1 additionally requires hint v1,
but does not require or imply ordinary `acquisition_page_versions`.
Missing, empty or future-only versions do not select the capability;
malformed declarations refuse negotiation. A capable connector exposes
`hint_scope`, `discover_hints` and, independently, `discover_hints_page`.
Advertising pages requires implementing the complete flat form too.

Only positively negotiated callers send:

```text
content-discover-changed --source SOURCE --delta-version 1 --change-hints-version 1 [--last-commit=BASE]
content-discover-changed --source SOURCE --delta-version 1 --change-hints-version 1 --acquisition-page-version 1 [--last-commit=BASE] [--cursor=CURSOR]
```

Exactly one `ChangeHints.to_json()` object travels on UTF-8 stdin, retaining
source, canonical family, account, item IDs, ref ranges, event IDs and metadata
revisions. Requests are at most 65,536 bytes, including whitespace. The caller
checks the encoded size before acquisition. A provider can use
`read_hint_request(sys.stdin.buffer, source, actual_declaration)` before
backend acquisition to bound its read to the limit plus an overflow byte,
decode strict UTF-8/JSON and check the claim's actual source/family/account.
The declaration must describe the provider's actual selected connector,
not an unverified caller-provided identity.

The connector keeps its existing one-crawl metadata snapshot and argv-list,
headless launch and timeout owner. Only hinted calls supply stdin.
Attached base/cursor values preserve leading hyphens and empty checkpoints;
NUL cannot cross the argv boundary.

## Replies and recovery

Replies retain the complete negotiated delta fields and executing
`source_delta` scope echo, plus `change_hints_version: 1` and `change_hints`
containing the complete v1 object. The decoded semantic claim must match,
not merely its item count or scope. The echo must retain the negotiated
hint capability and family/account/target.

The delta `commit` must equal the original polling base, including `null`
versus `""`; metadata commits never replace it. Flat completion covers the
entire named hint claim, not a polling interval or full corpus. Explicit
tombstones remain delta evidence; hints and absence are not delete authority.
A flat reply must omit `cursor` or set it to `null`; any other value refuses
before entry parsing, even if the reply also declares an acquisition page.

Hinted pages additionally require `acquisition_page_version: 1`, explicit
`cursor`, and positive hinted-page support in the echo. Shared unit validation
retains the combined 256-upsert/tombstone limit and bounded NUL-free cursor.
`complete: true` certifies the unit; only `cursor: null` completes the claim.

The existing v5/v6 journal retains the immutable claim, polling base,
effective scope, generation, acknowledged units and continuation history.
Its 128-unit invocation bound and explicit caller page requirements are
unchanged. Retained work cannot become flat polling or full reconciliation
after a failure or capability withdrawal. Source/recovery hashes remain
unchanged; no separate transport journal, queue or lock is introduced.
Partial replies, changed claims/scope/base and incompatible pending state
refuse without discarding progress or applying partial indexing effects.

## Compatibility and qualification

All four baseline verbs and ordinary flags/replies remain available.
Required hints on an old provider refuse rather than lose event intent.
A failed new call is never retried with legacy syntax: a lost result or
parser-like error does not prove that no effects occurred.

The four actor-free controls in
`tools/promotion_unit_tests/test_external_provider_hints.py` cover declaration,
byte codec, scope/claim/base refusal and distinct flat/page responses.
The plugin's opt-in process/native controls use strict synthetic provider
parsers and the actual connector, collector, journal and native engine:

```sh
tools/run-tests agent-index --test-file tests/test_provider_hints.py --test-file tests/test_provider_hints_integration.py --allow-explicit-tiers
```

They exercise rollback, exact argv/stdin, unchanged polling state, interrupted
acquisition and fresh-process resume without reacquiring acknowledged units.
They do not qualify a live provider, native Windows or finite nested backend
work. Request-size bounds do not bound construction of caller objects,
provider output, aggregate manifests or cross-process HTTP accounting.
Point hints v2, polling-refresh transport and live provider/caller migration
remain separate capabilities and acceptance gates.

## See also

- [Architecture](architecture.md)
- [Consumer migration](consumer-migration.md)
- [Work-count boundaries](work-counts.md)
