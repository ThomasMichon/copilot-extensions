# Hosted query selectors and optional metadata

Back to the [canonical effort](README.md).

**Receiver/client source implemented and locally qualified; publication and
consumed-receiver qualification remain open. No ordinary caller migration.**
[Issue #15091](https://github.com/ThomasMichon/copilot-extensions/issues/15091)
owns this finite query-transport slice. The existing
[standalone-service effort](../agent-index-standalone-service/README.md)
retains service/package/lifecycle ownership; source-domain, Gateway, corpus,
model and deployment owners retain their boundaries.

## Vision and existing owners

This is vision-closing work for
[source-and-facet scoping](../../../visions/plugins/agent-index/README.md#source-and-facet-scoping)
and the
[reusable extension seam](../../../visions/plugins/agent-index/README.md#reusable-engine-extension-seam).
It follows the existing
[version-skew-safe contract pattern](../../../docs/patterns/service-contract-evolution.md).
It does not add a query algorithm, registry, queue or service.

The shared `SearchEngine` already accepts path/facet/model selectors, and
the store already owns matching, source qualification, ranking and finite
candidate windows. Hosted search forwards a smaller field set; similarity
forwards fewer fields still. The common hit serializer omits metadata.
A consumer cannot preserve the existing richer query meaning merely by
calling those narrower endpoints.

The current GET handlers also ignore unknown query parameters. Sending
new filter parameters to an old receiver can therefore produce an apparently
successful, broader query. Package-version equality is not a solution to
independently deployed clients and servers.

## Finite contract boundary

Add a versioned hosted-query contract to the **existing running receiver's**
`/health` response. Version 1 covers the selectors below and explicit
metadata-bearing replies. Missing metadata means unknown support, not support
for the latest payload. Ordinary existing calls require no new preflight.

Keep the existing `GET /search` and `GET /similar` behavior and serialization
unchanged. Expand the same owned operations with strict, versioned **POST
read forms**. The first request version is a JSON integer `1`, not a package
version. Unknown request fields or unsupported versions refuse before
creating/querying an engine. A legacy receiver has no POST form and returns
a method error rather than executing an unfiltered GET.

The distinct method is justified by that concrete legacy failure: adding a
required GET parameter cannot make an already deployed receiver stop ignoring
it. Both methods must reuse the same execution/filter owners, not fork the
query implementation. No CLI verb or second daemon is added.

| Operation | Baseline selectors retained | Additional existing-core selectors |
|-----------|-----------------------------|------------------------------------|
| Search | query, limit, source, language, repo | file_path_glob, labels, camera, voice, model |
| Similarity | chunk ID, limit, source | min_score, language, file_path_glob, repo, labels, camera, voice |

The three facet lists retain the core's existing list semantics. No comma
splitting, renamed facet, arbitrary expression language or independently
implemented matching is introduced. Search model selection does not provision
a model or change configured profiles; similarity retains the indexed chunk's
own embedding space.

An explicit `include_metadata` option adds the stored metadata object to
each returned hit. Its absence/false value preserves the existing hit shape,
and text rendering stays unchanged. Do not invent missing metadata or replace
source/account authorization with a facet predicate.
The versioned response identifies the executed query contract so clients can
refuse a missing or incompatible response instead of accepting broader results.
This is a wire compatibility field, not a new authorization or attestation owner.

## Expand, migrate, contract

1. Expand the receiver first: expose the version through its existing health
   handshake, accept the strict read requests and retain legacy GETs.
2. Extend the Python client with optional selectors/metadata. Baseline calls
   continue using the existing GET form without a capability request.
   A call requiring new semantics checks the actual peer before sending the
   new form, validates its response contract and never falls back to GET.
3. Qualify new/new, old/new, new/legacy and provider rollback independently.
   Do not retire a baseline form or migrate CLI/MCP/Gateway callers in this
   slice. A service upgrade alone is not proof every caller has migrated.

The client's existing read-only request restriction may admit these two
named POST reads, not arbitrary POST/lifecycle operations. Server-side
authentication, installation/instance admission and authorization remain the
existing owners. Gateways/proxies that do not support the new read method
must fail explicitly; this proposal neither changes their allowlists nor
substitutes credentials or bypasses them.

If the receiver rolls back between negotiation and execution, an unsupported
method/version or missing response contract remains an explicit failure.
There is no unfiltered retry, guessed support or query-success-shaped empty
reply for contract incompatibility. Existing genuine backend-unavailable
responses retain their meaning.

## Resource and execution boundaries

The change forwards selectors into the actual selected `SearchEngine` and
uses the existing source-read/drain boundary. Point-domain refusal and
authorized source isolation must apply identically to the new read forms.
No direct native-store shortcut, unqualified reader or second query engine
may bypass those checks.

Validation/refusal occurs before model readiness or query embedding.
Ordinary calls add no handshake. An explicitly richer call may add one
bounded health request; it must not start a helper subprocess, enumerate
sources or cause indexing, maintenance, model provisioning or lifecycle work.
Do not introduce a cache that can silently reuse capability evidence after
the selected peer changes.

This slice preserves existing ranking and finite-window behavior; it does
not claim exhaustive top-N retrieval, constant physical lookup cost, a
particular model's quality or complete dual-model host configuration.

## Plan

- [x] Review this contract before runtime implementation.
- [x] Expand the existing receiver and shared serializer without changing
      baseline GET/output or query/filter/lifecycle owners.
- [x] Add conditional Python-client use and truthful unsupported-peer and
      rollback behavior; leave ordinary CLI/MCP/Gateway callers unchanged.
- [ ] Publish and qualify the consumed receiver separately from source merge.

## Validation Plan

- [x] Real HTTP/ASGI transport controls preserve every scalar/list selector
      through decoding into the actual engine callable and optional metadata
      through response serialization. Include quoted/path-glob and multi-value
      cases; do not mock past the construction being qualified.
- [x] An old client reaches the new receiver with unchanged GET meaning and
      default hit/text output. A new baseline client reaches a legacy peer
      without requiring new metadata.
- [x] A new required query refuses missing/malformed support, an unsupported
      receiver and rollback without issuing an unfiltered query. An old
      receiver's actual method rejection must precede engine/query work.
- [x] Unknown fields, boolean/noninteger or unsupported versions and malformed
      replies refuse truthfully. Contract failures cannot become successful
      empty searches.
- [x] Existing authenticated reads, identity/drain admission, point-domain
      refusal and source isolation still apply; only the named read operations
      pass the client's read-only restriction.
- [x] A bounded opt-in native packet compares filtered search/similarity and
      metadata against the existing direct-core path. Keep small wire
      contracts in required CI and native composition in its existing lane.

## Remaining parent gates

This finite contract does not complete the count-based matrix, source/data
correctness-owner acceptance or real-workload consumer evidence. Complete
model/query-mode configuration, status/task/SSE UX, provider packaging,
existing-data migration and operational rollback remain separate.
No service, credential, corpus, model, route or deployment operation follows
from reviewing this proposal.

## Source qualification

The [source contract](../../../plugins/agent-index/docs/hosted-query-reads.md)
records the implemented request/response and mixed-version behavior.
The [implementation journal](journal/2026/11.30%20hosted-query-transport.md)
separates the 71-case actual transport/native/legacy packet, 16 focused
actor-free query/point-client controls and required unit admission from
publication, installed receiver support and eventual consumer migration.

## Proposal delivery

[PR #15094](https://github.com/ThomasMichon/copilot-extensions/pull/15094)
merged as `802580d422dae3312fe3ba0f103b04678323da86` after current-head approval
and required green CI. All three authored document blobs match the actual
merge, and guarded source reconciliation retains the original attributed
commit. The next finite slice implements the receiver and conditional client
under this reviewed contract, not a live caller migration.

The current parent Plan and Validation Plan were reread after merge; all ten
items remain open, including the two new query qualification items. The
original #9023 issue is a closed audit/planning intake, not the effort's
implementation-completion gate; #15091 remains open for this bounded work.
