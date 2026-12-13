# Hosted query reads

Back to the [architecture](architecture.md#service-http-surface).

The existing query service supports optional path, facet and model selectors
through versioned POST read forms. These use the same selected `SearchEngine`,
source-domain fences, ranking and drain/read ownership as legacy GET reads.
They do not add an indexing service or change ordinary CLI/MCP callers.
Source support, publication, installed receiver support and caller migration
are separate facts.

## Selected receiver support

`GET /health` advertises the running receiver's contract:

```json
{"query_contract": {"schema": "agent-index.hosted-query", "versions": [1, 2]}}
```

The Python client's baseline calls retain GET without a health request.
A call requiring richer selectors (version 1) or explicit search modes and
execution metadata (version 2) makes one health request to that selected peer,
requires the matching version and submits one POST read. It validates the
response contract and never retries an unfiltered GET or downgrades to an older
version. Support is not inferred from a package version or cached across calls.

A missing, malformed or unsupported declaration refuses the richer call.
A rollback between negotiation and execution can produce a method/version
error or an incompatible response; that remains a failure, not an empty
successful query. Legacy receivers' GET handlers can ignore unknown parameters,
which is why richer semantics use a distinct, strictly parsed method.

## Detailed search and version-2 wire contract

`SearchEngine.search_detailed()` supports explicit `vector`, `fts` and
`hybrid` modes and returns hits with the executed mode, score type, degradation
and engine availability. Vector-only fusion uses the existing finite ranked
window without requiring FTS readiness; FTS and hybrid retain source-aware
coverage checks. Detailed searches propagate FTS, vector and content-hydration
backend errors rather than reporting empty matches. The existing list-returning `search()`
keeps its legacy behavior.

For reopened legacy stores, detailed reads can discover an existing FTS index
from durable table metadata without rebuilding it. Hybrid fusion reuses the
hydrated lexical results rather than hydrating them a second time.

Hosted query version 2 exposes this path on `POST /search` when a caller sends
`query_contract_version: 2`, with optional `mode` (`"hybrid"`, `"vector"` or
`"fts"`, default `"hybrid"`). Version-1 `POST /search` requests remain
unchanged and reject `mode`; `POST /similar` remains version 1.

Successful version-2 replies include `query_contract_version: 2`,
`available: true`, `hits` and an `execution` object containing `mode`,
`score_type`, `degraded`, `degradation_reason`, `used_engines` and
`unavailable_engines`. Failed or unavailable version-2 replies retain
`query_contract_version: 2`, `available: false`, `error` and `hits: []`
without an `execution` object.

`AgentIndexClient.search(..., mode=..., include_execution=...)` selects
version 2 only when `mode` is supplied or `include_execution=True`, and refuses
a version-1-only peer before sending a search request. Leaving both unset keeps
existing GET and version-1 POST behavior unchanged.

## Version-1 requests

Both operations require a JSON integer `query_contract_version: 1`.
Unknown fields, boolean/string/noninteger versions and unsupported versions
return validation errors before query-engine creation. JSON facet lists retain
the core's OR-within-each-facet semantics; lists are not comma-split.

| Field | `POST /search` | `POST /similar` |
|-------|----------------|-----------------|
| Term | `query` string | `chunk_id` string |
| Common selectors | `limit`, `source`, `language`, `repo`, `file_path_glob`, `labels`, `camera`, `voice` | Same |
| Operation-specific | `model` | `min_score` |
| Optional result | `include_metadata` boolean, default false | Same |

`limit` defaults to 10 and `min_score` to 0.0. Other selectors default to null.
Path globs, source/repository matching and facet eligibility remain core-owned;
the transport neither translates them into a second expression language nor
uses them as an authorization boundary. Search model selection uses configured
query clients, not model provisioning. Similarity reuses the seed chunk's
indexed embedding space and performs no query embedding.

For example:

```json
{
  "query_contract_version": 1,
  "query": "incremental indexing",
  "limit": 5,
  "repo": "example/project",
  "file_path_glob": "docs/*.md",
  "labels": ["design", "triage,ready"],
  "model": "prose",
  "include_metadata": true
}
```

The Python `AgentIndexClient.search` and `.similar` methods expose these
optional selectors. Existing search `source`/`language`/`repo` and similarity
`source` calls still use their original GET forms when no richer option is
requested. `include_metadata=False` alone does not select a new contract.

## Responses and failure meaning

Successful POST reads include `query_contract_version: 1`, `available: true`
and the existing `hits` array. The term is echoed as `query` for search and
`id` for similarity. Requested metadata is the actual stored object on each
hit; an absent or invalid backend object is an error, never fabricated `{}`.
Its absence/false value leaves the old hit shape and text rendering unchanged.

Genuine backend/query failures retain `available: false`, an error string and
empty hits, with the executed query version. A malformed response is a client
error, not query-success-shaped emptiness. Passive and draining receivers
retain their existing HTTP 503/retry admission behavior.

The authenticated read client's operation restriction admits only the two
named POST reads in addition to its existing GET reads. It still refuses
indexing, lifecycle and arbitrary POST operations. Existing endpoint identity,
credentials and authorization owners remain unchanged. A proxy or Gateway
that does not support POST reads must refuse them; the client neither changes
its allowlist nor substitutes credentials.

## Qualification and rollout

Small actor-free capability, response and metadata controls belong to required
unit CI. The separately selected ASGI packet
`tests/test_hosted_query_transport.py` carries actual HTTPX request/JSON
serialization into the receiver with a capturing query backend. The native
`tests/test_hosted_query_native.py` packet compares filtered search/similarity,
metadata and unchanged table versions with the direct core in legacy and
source-aware stores. The existing point-domain refusal test also covers both
POST forms before query embedding or indexed-data mutation.

Expand receivers before migrating callers, retain baseline forms across
upgrade/rollback and verify the actual installed receiver independently.
No CLI/MCP/Gateway migration, live store conversion or deployment follows
from this source contract. Ranking and finite candidate-window limitations
are unchanged; transport parity is not exhaustive top-N or model-quality proof.
