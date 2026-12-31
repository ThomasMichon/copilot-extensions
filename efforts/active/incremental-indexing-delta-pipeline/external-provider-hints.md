# External Provider Change-Hints Wire

Parent: [Incremental Indexing Delta Pipeline](README.md#plan).
Claim: [#14961](https://github.com/ThomasMichon/copilot-extensions/issues/14961).

**Reviewed agent-recommended contract; the shared bridge is implemented in
source.** The [runtime contract](../../../plugins/agent-index/docs/external-provider-hints.md)
owns realized behavior. Release, provider/caller migration and activation
retain their separate gates.

## Existing owners and the concrete gap

The shared [hint preflight](../../../plugins/agent-index/src/agent_index/indexing/hinted_crawl.py)
selects an explicitly capable callable bound to the exact source/family/account.
The [typed v1 codec](../../../plugins/agent-index/src/agent_index/indexing/change_hints.py)
retains item IDs, distinct ref ranges, event IDs and metadata revisions.
The [page collector](../../../plugins/agent-index/src/agent_index/indexing/paged_crawl.py)
already owns immutable hinted claims, retained units, continuation history,
generations and unchanged polling cursors through the existing journal.

The [external bridge](../../../plugins/agent-index/src/agent_index/sources/providers.py)
supports separately negotiated deltas, ordinary pages and full snapshots,
but does not advertise hint consumption. A required hinted call cannot use
that boundary. An ordinary changed-entry reply does not carry the required
event intent, and falling back to polling/full discovery would lose it.

This is vision-closing for
[good-citizen ingestion](../../../visions/plugins/agent-index/README.md#good-citizen-ingestion)
and [external providers](../../../visions/plugins/agent-index/README.md#external-content-domain-providers).
It follows the [contract-evolution pattern](../../../docs/patterns/service-contract-evolution.md)
and the [design principles](../../../docs/patterns/README.md#design-principles):
reuse an optional capability on the existing operation, keep providers
independently deployed, preserve strict syntax and fail on the actual gap.
No new daemon, registry, queue, source lock or acquisition journal is needed.

## Selected additive contract

### Executing-provider capability

Extend the existing `agent-index.source-delta` declaration returned by
`content-current-commit`, not the manifest or package version:

```json
{
  "commit": "informational-tip",
  "source_delta": {
    "contract": "agent-index.source-delta",
    "versions": [1],
    "family": "forge:issues:example/repo",
    "account": "opaque-effective-account",
    "target": "https://forge.example.invalid",
    "change_hints_versions": [1],
    "hint_acquisition_page_versions": [1]
  }
}
```

Both additions are optional distinct positive-integer arrays, absent/empty by
default. Existing unknown/additive JSON behavior remains intact. Hint v1
requires the existing delta-v1 scope contract. Hinted-page v1 additionally
requires hint v1; it does not fabricate ordinary-page or snapshot support.
Future-only support remains unavailable for this caller, not an automatic
upgrade. Malformed declarations fail rather than guess support.

Expose Python `hint_scope`, `discover_hints` and optional
`discover_hints_page` only after positive negotiation from the selected
executing provider. Reuse the current callable version attributes:
`change_hints_versions = (1,)`, plus `acquisition_page_versions = (1,)` for
hinted pages. Do not select support from a newer installed payload or add a
second handshake process. A connector retains its existing one-crawl metadata
snapshot; each acquisition reply still proves its executing scope/capability.

An advertised flat capability must implement complete flat results. An
advertised hinted-page capability must implement those pages as well; do not
repeat the mistake of advertising an optional page form without its required
flat compatibility form.

### Request on the existing changed-discovery verb

Use the existing verb with positively negotiated syntax:

```text
content-discover-changed --source SOURCE --delta-version 1 --change-hints-version 1 [--last-commit=BASE]
content-discover-changed --source SOURCE --delta-version 1 --change-hints-version 1 --acquisition-page-version 1 [--last-commit=BASE] [--cursor=CURSOR]
```

Send exactly one `ChangeHints.to_json()` object on UTF-8 stdin, including all
v1 fields; do not introduce a second hint representation or silently project
away IDs, ranges, events or revisions. The encoded request is at most
**65,536 bytes including any trailing newline/whitespace**. The caller refuses
larger requests before launching acquisition; the provider reads at most that
limit plus one byte, decodes strictly and rejects oversized, malformed or
trailing non-JSON data before backend acquisition. This is a transport limit,
not proof that constructing an already-large caller object is memory-bounded.
Do not split or truncate an immutable claimed envelope to fit the limit.

Stdin avoids Windows command-line limits and shell escaping for the full claim.
Keep the existing argv-list/no-shell launch and headless/timeout/cleanup owners.
Only negotiated hinted calls supply this stdin payload; legacy and ordinary
invocations retain their existing stdin/argv behavior.

Before calling the provider, require the exact requested source and negotiated
canonical family/account to match the supplied typed claim. The provider
independently checks that claim against its actual selected connector before
body acquisition. Credentials are not part of the payload or declaration.
Preserve `None` versus an empty checkpoint exactly. Continue using attached
values for opaque base/cursor tokens and existing NUL refusal at argv boundaries.

### Response and acquisition meaning

Retain the complete delta fields and `source_delta` executing-scope echo.
Add `change_hints_version: 1` and `change_hints` containing the complete typed
v1 object being acquired. Decode it through the existing codec and compare
the entire semantic claim, not only its scope or item count, before returning
entries. The echo must retain positive hint-v1 support and match the actual
family/account/target captured at negotiation.

For hinted pages, also require the existing `acquisition_page_version: 1`
and explicit `cursor`, plus positive hinted-page support in the echo.
Reuse ordinary page structural validation without pretending the provider
advertised ordinary polling pages. The existing limit of 256 combined
upserts/tombstones per unit and bounded opaque cursor remain unchanged.

Every hinted result retains **exactly the original polling checkpoint**,
including `None`. Metadata commits never substitute for it. Flat success
means complete acquisition for the named claim; page `complete: true`
certifies its unit, and only `cursor: null` completes that claim. Neither
case certifies full-corpus coverage or authorizes deletion from absence.
Hints alone remain neither tombstone nor completeness evidence.

Use the existing collector and pending-crawl owner for hinted pages, including
the current v5/v6 envelopes, claim/base/scope comparisons, generation and
continuation history, terminal replay and 128-unit invocation bound.
Keep caller-required paged acquisition and retained page provenance enforced
by their existing owners. Preserve ordinary source/recovery hashes; bind
the hinted claim through the existing journal rather than adding capability
bits, hint payloads or caller policy to hashed source configuration.
No transport-specific journal or automatic
discard/restart is introduced. Nested HTTP work, output-byte limits and
whole-manifest memory remain separately qualified provider properties.

## Compatibility, rollback and deliberate exclusions

Old callers ignore additive capability fields and keep all four baseline
verbs, syntax, output fields and effects. New callers use old/missing/future-only
providers for the existing equivalent ordinary paths; a **required hinted**
operation refuses rather than becoming an ordinary/full call.

Expand declaration/parser/receiver and provider support before conditionally
migrating callers. A single release never proves all executing providers
upgraded. Retain the old forms throughout consumer-upgrade and provider-rollback
windows; this proposal retires none.

Nonzero exits, malformed/partial replies, scope or claim drift, cursor cycles,
expiry and capability withdrawal preserve retained work and committed state.
Do not retry an effectful new invocation with legacy syntax after a failure:
a parser-looking error or lost result does not prove no effects.
Complete pending work with a capable compatible provider, or use an already
authorized explicit recovery owner; never relabel old progress as qualified.

`PointChangeHints` v2, polling-refresh transport, full-snapshot changes,
cross-process HTTP/acquisition counters, credentials and live registration
are not included. A provider whose hinted correctness depends on an
unsupported refresh or point contract must not advertise this capability
as a substitute. Existing source/account, store/checkpoint, lock, queue,
reader, component and service custodians retain their scopes.

## Validation and realization

- [x] Review declaration, stdin/response shape and byte ceiling before code.
- [x] Add small actor-free declaration/codec/response cases to required CI:
      malformed/future-only support, exact source/account/claim, unchanged
      cursor and both advertised result forms. No new exhaustive process matrix.
- [x] In the bounded opt-in process lane, run actual current/prior CLI parsers:
      new/new, old caller/new provider, new caller/old provider and rollback.
      Assert exact argv plus stdin, strict unknown-flag rejection, bounded UTF-8
      input, leading-hyphen tokens and truthful refusal without ordinary retry.
- [x] Through the existing engine/collector/journal, interrupt and reopen a
      hinted acquisition, preserve the original claim against trailing arrivals,
      resume acknowledged units, reject changed scope/base/claim/capability and
      prove no premature indexing or polling-checkpoint advance.
- [x] Cover flat-only support versus caller-required pages, incompatible pending
      state and v2 refusal without downgrade. Preserve current ordinary/full
      provider tests and old callable behavior.
- [x] Keep source, native qualification, release and provider/caller adoption
      distinct. Update the actual provider architecture/consumer docs only
      when implementation lands; plan review is not running support.

The source implementation can be delivered in bounded receiver/flat/page
slices, advertising only completed capabilities. No source adapter or live
caller migrates merely because this proposal merges.

## See also

- [Parent Plan and Validation Plan](README.md#plan)
- [Current provider architecture](../../../plugins/agent-index/docs/architecture.md)
- [Work-count boundaries](../../../plugins/agent-index/docs/work-counts.md)
