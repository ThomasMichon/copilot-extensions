# Indexing round work counts

`run_reindex()` adds a JSON-safe `work_counts` result with `version: 1`.
Existing result keys and their meanings remain unchanged. In particular,
`chunks_total` counts logical processing, not physical row writes.
The ordinary worker persists the nested result in its existing `result_stats`.
Consumers can ignore the additive field; no CLI/provider syntax changes.

Measurements are local increments at the existing synchronous owners,
with one snapshot at return. There is no exporter, daemon, new journal, coverage
authority or extra native row query. Mutation summaries read the existing small
receipt after successful clean publication. Independent/nested runs have separate scopes;
cancellation and exceptions reset the scope.

## Measured work

| Fields | Meaning |
|--------|---------|
| `manifests_acquired`, `identities_scanned`, `upserts_acquired`, `tombstones_acquired` | Successful acquisition outputs. Scanned identities use the connector crawl's existing statistic, not HTTP page size or a corpus cardinality. |
| `manifests_applied` | Successfully applied manifests, including empty ones and replayed pending work. This is not an acknowledged cursor count. |
| `files_chunked`, `files_reused`, `chunks_generated` | Successfully chunked files, compatible file-checkpoint skips, and coalesced chunker outputs. |
| `checkpoint_lookup_keys`, `checkpoint_rows_found`, `checkpoint_rows_written` | Selected file lookup inputs/results and successfully submitted checkpoint rows. Not all SQLite reads/writes or invalidations. |
| `content_rows_upserted` | Actual primary rows returned by the content-upsert API, including updates; identical skips return zero. |
| `file_chunk_ids_deleted`, `stale_chunk_ids_deleted` | Canonical IDs removed by explicit file deletion and per-file stale reconciliation, respectively. Not vector rows per model or source-GC totals. |
| `models[model_id].candidate_chunks`, `.reused_chunks` | Routed candidates and pairs omitted by verified embedding coverage. File-level skips never reach this stage. |
| `models[model_id].embed_calls`, `.chunks_submitted`, `.chunks_embedded` | Calls attempted, chunks submitted and vector rows returned by the embedding client. Returned rows alone do not prove valid/stored embeddings. |
| `models[model_id].vector_rows_upserted` | Actual primary vector rows returned by that model's upsert API. |
| `fts_ensure_attempts`, `fts_ensure_completed` | Engine finalization calls to ensure FTS availability/currentness. Not full rebuild counts; the API's boolean reports availability. |
| `cluster_pass_attempts`, `cluster_pass_completed`, `cluster_pass_failures`, `cluster_cache_hits` | Actual clustering calls, successful/failed calls and coverage-cache reuse. A legacy swallowed pass failure still records its attempt/failure. |
| `source_mutations[source]` | Ordered successful source-application summaries, after store work, cursor save and pending-journal completion. Retained replay and fresh acquisition are separate entries. See below for scope and unavailable values. |

All row counts describe the engine batch writer's primary API operations,
**not storage-engine I/O,
fragments, transaction counts or secondary provenance/metadata updates**.
No-op primary upserts can still perform selected-ID comparison reads; these
counts do not establish their physical I/O cost.

The optional `http` object covers only the shared `GoodCitizenSession` boundary:
`attempts` counts client request calls, `retries` counts additional calls after
retryable failures, `responses` counts returned responses, `response_bytes`
counts decoded payload bytes (including unsuccessful statuses),
`not_modified` counts 304s, and `json_results` counts successfully parsed
terminal JSON results. Timeouts count as attempts without responses. These are
not wire-level redirect/transport retries, provider-semantic pages, identities,
item/comment body counts, or compressed network bytes.

`http_by_purpose` is an additive breakdown of those same counters. Its closed
keys are `metadata`, `identity_page`, `item_body`, `comment_page` and
`unclassified`; every observed request belongs to exactly one key, so each
field's sum equals the aggregate `http` field. Retries, unsuccessful response
bytes, 304s and JSON parse failures stay with the original request's purpose.
Nested indexing runs keep their own breakdowns, just as they keep aggregate
counts. The vocabulary never records endpoints, item IDs, account identities
or arbitrary caller-provided labels.

`GoodCitizenSession.get_json`, `get_bytes`, `post_json`, `request_json` and
`paginate_continuation` accept the optional local keyword `purpose`, defaulting
to `unclassified`. It is not sent as an HTTP parameter/header or added to a
provider protocol. An unsupported label refuses before any request, even
outside a measured run. Existing callers retain the same HTTP behavior and
aggregate counts. Consumers may ignore the additive result field; the
work-count format remains version 1.

`get_bytes` returns an `ApiResult` containing the response's decoded body bytes,
without text or JSON parsing. It uses the same request, retry, rate-limit and
purpose-accounting path as JSON requests. Raw responses contribute attempts,
responses and decoded payload bytes, but not `json_results`. Parameters and
headers are retained; ETag use is opt-in, and a 304 still returns
`not_modified=True` with `data=None`, not an empty successful file. HTTP errors
still raise. Callers retain their own content-size and decoding policies.

The built-in GitHub connector classifies principal/installation probes as
metadata, issue listings as identity pages, targeted issue/PR retrieval as item
bodies and comment pagination as comment pages. The category describes the
**request's purpose**, not exclusive payload contents: an issue-list response
also includes item bodies. Request/page counts are not parsed item/comment
counts, and retries do not prove successful acquisition. Other connectors
using this shared session remain explicitly unclassified until their own
request owners opt in; this is not provider-wide semantic accounting.

The built-in Azure DevOps connector classifies WIQL/saved-query execution and
PR listings as `identity_page`, full work-item batches and point PR-description
reads as `item_body`, ID/date,
repository and account probes as `metadata`, and work-item comments/PR threads
as `comment_page`. Continuations and failed responses retain their purpose.
PR listings also return descriptions, even during ID-only path discovery:
request purpose is not an exclusive payload-content category.
The existing buffered `paginate_continuation` helper accepts an optional local
`on_page(ApiResult)` callback after each non-304 JSON result, before requesting
the next page. Azure DevOps observes PR records there, so later HTTP/JSON failure
does not erase already-parsed work. The default list return, request order and
provider protocol stay unchanged; the callback is not an acquisition commit.

`acquisition_by_source[source]` separately counts parsed records at the built-in
GitHub connector's existing issue-list, targeted-item and comment parsers:

| Field | Meaning |
|-------|---------|
| `identity_records` | Object records in issue-list arrays, including PRs, duplicates and records later rejected by semantic validation. Not unique identities or admitted items. |
| `item_body_records` | Issue-list or targeted-item objects containing a string or null `body`. A listing can supply both an identity record and an item body; a later targeted fetch counts that body again. |
| `comment_body_records` | Objects containing a string or null `body` in comment arrays, including duplicate records later rejected. |

Counts describe successful JSON parsing of the expected list/object shape,
before scope, revision, pagination-completeness and identity admission checks.
Missing or nontext/non-null body fields do not count as bodies; nonobject array
members do not count as records. Empty strings and null bodies count as returned
bodies, not absent traffic. A truncated page contributes its returned records
even if the acquisition subsequently refuses; no manifest or coverage is implied.
HTTP retries, 304s, failed statuses and JSON parse failures add no parsed records.
Already-parsed earlier pages remain counted if a later request fails.
Resuming a saved acquisition plan does not recount its saved identities or bodies;
only new provider responses enter these counters.

An empty parsed page creates a source entry with zeros. A missing source entry
means no participating parser was observed in this invocation, **not zero
provider work**. Other connectors/transports are not qualified by these counts.
Nested runs keep separate observations. These additive version-1 fields do not
add requests or alter provider validation, checkpoints, journals or coverage.
Consumers read field presence from the actual result: an older producer without
`acquisition_by_source` is unmeasured, not measured zero. Existing readers may
ignore the optional mapping; no new invocation or required capability is added.

Azure DevOps uses the same counters under its `ado:<org>/<project>:workitems`
and `:pulls` child sources. WIQL/saved-query `workItems` objects and relation
`target` objects count as identity records before union/deduplication. PR-list
objects likewise count before deduplication. Timestamp-based discovery with PR
queries refuses before acquisition; that failure is not a successful no-op round.
Work-item full-batch objects count once as bodies when their `fields` contain at least one
string/null `System.Description`, `Microsoft.VSTS.TCM.ReproSteps` or
`Microsoft.VSTS.Common.AcceptanceCriteria`; ID/date metadata probes do not count.
PR descriptions use the string/null `description` field. Work-item comments
use `text`, and comments nested in PR threads use `content`. Missing/nontext
fields do not count as bodies. Multiple body fields in one work item still
count as one record, not one body per field.
Reacquiring a nonempty selected PR description counts the point response as another
body, not another listing identity. The preview remains a returned body record;
neither count alone certifies completeness or successful identity validation.

These are returned records, including duplicates, subsequently filtered bodies
and parsed comment objects on a page later refused for malformed members.
Query records do not imply unique IDs; body counts do not imply admitted
documents, durable progress or snapshot completeness. Already-parsed pages
remain visible when later acquisition fails; failed HTTP responses do not
count their error payloads as acquired bodies. No configured queries means no
participating parser observation, not an observed empty source.

`http: null` means this transport was not observed in the round, **not zero
provider traffic**. Qualified
[external-provider observations](external-provider-work.md) are reported
separately in `external_by_source`, never silently mixed into these direct
counters. Missing/rolled-back support and other transports remain unmeasured.
An empty purpose mapping likewise means no classified shared-session boundary
was observed, not that every source performed zero work.
Unlisted work is likewise unavailable, not implicitly zero. Do not use this
partial instrumentation to claim the entire scale acceptance matrix passed.

## Source mutation summaries

Each entry has `available`, `write_commits`, `logical_commits`, `tables`, `epoch`
and `generation`. In a participating source-aware store, `write_commits` counts
successful **outer** writer transactions in that application, including
identical no-ops and physical-only maintenance. Nested content/vector writes
share the outer commit. `logical_commits` counts those transactions whose witnessed table transitions
are treated as logical changes by the existing maintenance-exemption policy.
It is not a semantic comparison of every row. `tables` is their sorted union, not the manifest's
claimed inputs. Metadata-only changes report only tables actually changed;
canonical tombstones include affected model tables. Empty applications report
zero observed writes and logical changes.

`epoch`/`generation` describe the last observed writer's successfully persisted,
witness-qualified optional logical projection. They are null when no writer
was observed or the optional coverage was unavailable/dropped. Missing physical
witnesses make `logical_commits` and `tables` null, never measured zero.
Unselected legacy stores report `available: false` and all other fields null.
An empty list/missing source means no successful source publication was observed,
not proof that no partial store work happened.

Observation is execution-context-local and restricted to the same domain.
It does not itself hold exclusion or change generation policy. The shared
engine's [prepared application](prepared-application.md) finishes model/network
calls before entering one outer source-aware writer, so normal multi-batch
source application reports at most one logical commit. Other callers can still
perform several independent transactions within an observation. Interleaved writers in
other contexts do not enter its counts; its generation is not a source-exclusive
watermark. These results must never authorize cache reuse, source advancement
or recovery. Existing witnessed projection/FTS coverage remains authoritative.
Final all-source GC, FTS and clustering occur outside these source summaries.

## Recovery and failures

Counts describe the current invocation, not cumulative task history. Replayed
pending acquisition contributes application work without another acquisition
count. Fresh acquisition in that retry is counted separately. Successfully
completed operations before a failed legacy source remain visible alongside
`sources_failed`; they are not subtracted to simulate rollback.
Fatal exceptions/cancellation return no successful result snapshot and retain
the existing worker failure semantics.

An application that fails during data writes, source-state save or pending-journal
completion emits no successful mutation summary. Earlier completed source
applications remain in a returned partial round. A retry reports only the writes
it performs; compatible writes from an earlier failed attempt may be reused.
This is not exactly-once lifetime accounting across crashes or transactional
rollback of a whole source delta. Preparation counts actual engine calls only
in the attempt that makes them; replaying cached vectors does not invent new
embedding calls. Pair candidate/reuse counts still describe application-time
coverage selection, which preparation failure may never reach. File lookups
include both preparation's selected checkpoint snapshot and the pre-writer
freshness check. Whole-store physical I/O qualification remains separate work.

`tests/test_work_counts.py` qualifies native single/two-model rounds in both
storage layouts, unchanged/replayed content, metadata reuse, changed text,
tombstones, interrupted embedding/recovery, HTTP retries and scope isolation.
It also checks purpose totals, closed-label refusal and unchanged POST/
continuation request payloads.
`tests/test_hinted_crawl.py` checks real hosted identity acquisition and worker
serialization of the nested counts.
The existing GitHub connector, hints and polling tests also qualify parsed
record counts through synthetic HTTP, including listing bodies, comment pages,
rejected duplicates, source/nested-scope separation, 304/unmeasured distinction
and interrupted acquisition followed by journal resume.
The Azure DevOps connector tests additionally distinguish the full selected
query scan and metadata probes from changed work-item bodies, account/repository
metadata from embedded PR descriptions, duplicate records from admitted entries,
and parsed partial comments from refused acquisitions. This is synthetic
transport coverage, not live-provider or durable Azure DevOps page adoption.

## Native round qualification

The opt-in Linux T3 `tests/test_native_delta_matrix.py` composes the actual
`run_reindex()` entry point, synthetic delta connector, injected one/two-model
clients, path-index SQLite and native stores in both layouts. It runs no-op,
one-item text edit, replay, metadata-only edit, rename, model-profile revision
gap and tombstone against 100, 10,000 and 100,000 unchanged items. The prepared
profiles explicitly prepare canonical `chunk_id`/`file_path` and model
`chunk_id` B-trees. Additional ordinary source-aware one/two-model profiles
seed the corpus through `run_reindex()` itself, without fixture index
preparation. Their synthetic chunker emits distinct chunks of one bulk file;
the seed is deliberately unmeasured, with its own large batch size. Measured
rounds restore the ordinary batch setting. This qualifies fresh selected-layout
ingestion and finite tail upkeep, **not adoption of existing nonempty unindexed
stores, long-lived consolidation or legacy automatic bootstrap**.
No real provider, engine service or consumer deployment is involved.

Each round compares stage counts across sizes. Native empty-query plans execute
the actual query objects, and Linux `/proc/self/io` records process read/write
characters, including cached I/O and waited-for children. Diagnostic plan replay
is included conservatively in that I/O, not subtracted. These counters are not
physical disk traffic or CPU bounds. The measured region includes final FTS
maintenance; setup, reference rebuilds and correctness reads are outside it.
Changed projections match clean engine reference builds; counts and unchanged
sentinels retain the base corpus. Native query totals must remain below 64
scanned rows and 64 read I/O operations per finite round. Process reads may grow
by at most 2 MiB and writes by at most 512 KiB above the 100-item baseline to
allow native manifest/index metadata, rather than a corpus-proportional scan.

The initial unprepared-store experiment failed these physical-work budgets even
though stage counts were equal and projection correctness passed. At 100,000
unchanged items, a one-item edit read about 40/57 MB in legacy single/two-model
stores and 84/116 MB in source-aware stores. Ordinary selected-layout ingestion
now owns empty-table preparation and budgeted tail coverage; see
[prepared application](prepared-application.md). Existing nonempty unprepared
data still refuses an ordinary rebuild and requires explicit preparation.
An explicit prepared fixture must not silently waive that boundary.
Prepared source-aware FTS refresh also exposed unrelated scalar-index rewrites
from combined `optimize()`; the incremental child now appends only the FTS delta.
The native helper regression separately forbids compaction, version cleanup and
full FTS rebuilding, retains scalar segment/fragment identities and old versions,
and verifies fresh replacement text and absence of deleted old hits. Actual FTS
unindexed-row metadata must fall from one to zero; searchability alone could
come from fallback scanning. The helper also refuses unknown or incomplete
post-update coverage before the existing owner can publish it as current.

The existing opt-in `tests/test_native_github_poll_matrix.py` additionally
requires exact parsed identity/item/comment counts in its ten unchanged rounds.
Its cross-size comparison includes these counts alongside HTTP purposes and
engine work. Overlap includes embedded listing bodies, interrupted acquisition
retains parsed work, resume omits saved-plan records, truncated pages do not
imply admitted work, and foreign-account refusal remains unobserved.

The broader acceptance matrix remains open: existing-store preparation,
bounded consolidation over many rounds, hosted pagination/body accounting,
cluster-enabled composition, source/account isolation at scale, interrupted
native composition, consumer provenance and authorized rollout are separate
qualification work. The native FTS-only path does not itself prepare missing
scalar indices; ordinary source publication owns that separate budgeted work.

See [architecture](architecture.md) and the
[consumer migration recipe](consumer-migration.md).
