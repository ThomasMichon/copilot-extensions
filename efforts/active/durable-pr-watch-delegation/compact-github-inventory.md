# Compact GitHub repository inventory

Back to [Durable PR-Watch Delegation](README.md) and its
[observation readiness gate](prime-time-readiness.md).

**Status:** Reviewed in [#15890](https://github.com/ThomasMichon/copilot-extensions/pull/15890);
native provider merged in [#15892](https://github.com/ThomasMichon/copilot-extensions/pull/15892);
Core consumer merged in [#15895](https://github.com/ThomasMichon/copilot-extensions/pull/15895)
and released through [#15900](https://github.com/ThomasMichon/copilot-extensions/pull/15900).
One authorized adoption completed inventory within its original limits;
L1 snapshot freshness remains open.
**Tracking:** [#6007](https://github.com/ThomasMichon/copilot-extensions/issues/6007).
This is an agent-recommended refinement of the existing observation lane,
not a new population, credential owner or polling loop.

## Problem and scope

The native REST inventory downloads full PR records but projects only open PR
numbers. A smaller page can fit the existing capture bound while reducing the
population covered by a finite page allowance. Increasing the response cap,
number of pages, deadline or concurrency is not the proposed remedy.

Add a compact, explicitly selected GitHub.com inventory profile inside the
existing `pr-watch inventory` operation. This closes
[efficient and fair observation](../../../visions/plugins/agent-pull-requests/README.md#efficient-and-fair-observation)
and follows
[service contract evolution](../../../docs/patterns/service-contract-evolution.md).
Inventory completeness remains distinct from complete, fresh per-PR snapshots.
This slice cannot by itself pass L1 or qualify snapshot batching.

## Provider-first contract

Keep the current REST invocation, defaults and version-1 response unchanged.
Add an optional `agent-worktrees.pr-inventory-query/v1` capability to the
existing executing-runtime inventory declaration. A selected query profile
uses a separately identified response envelope, including bounded inventory
and query-accounting/backoff evidence; older callers never receive it.
Do not infer support from a package version or try a query and replay REST
after an error.

Use a source-owned query for one explicit GitHub.com repository:
`repository(owner, name)`, its `nameWithOwner`, and open `pullRequests` with
`number`, `state`, `totalCount` and `pageInfo`. Use creation-order pagination
and validated cursor variables. No organization enumeration, check-suite App,
review, check, body, diff or source traversal belongs in this inventory query.
There is no caller-supplied query, fragment, mutation or endpoint.

Reuse the existing fixed-endpoint query transport, per-send typed observation
credential source, bounded capture/process owner and quota decoder. The
transport may share an internal sender, but public native entrypoints accept
only their source-owned query shapes. Keep HTTPS, no proxy/redirect/retry,
credential expiry and secret-free argv/output semantics unchanged.

The optional profile retains the inventory owner's maximum page size of 50,
caller-selected page/member limits and whole-operation deadline. The initial
observer selection remains four pages, 200 members, at most 60 seconds and a
1-MiB capture per response. Bound query fanout explicitly and require the
expected primary cost of one point plus valid remaining/reset evidence.
HTTP request allowance, primary points and shared secondary throttling are
separate constraints. Selecting a page size up to 50 is not permission to
increase any existing deployment's independently selected limit.

Validate repository identity, positive distinct PR numbers, open state,
connection cardinality, total count and advancing bounded cursors. Retain
accepted earlier pages on a later failure, but never turn a truncated,
malformed, throttled or inaccessible result into complete membership. A
terminal page whose accepted member count matches its consistent total count
can establish a complete traversal, including an empty repository and a result
exactly at the selected member cap. Nonterminal pages at a cap remain partial.
Pagination is not an atomic forge snapshot; the contract does not claim
point-in-time consistency during concurrent PR changes.

## Existing observer and durable admission

The existing observer selects compact inventory independently of scalar versus
batch snapshots. Reuse its current account/API-scoped query admission and
durable backoff state, not another ledger. Require that persistent owner when
query inventory is selected, even if snapshots remain scalar.

Admit before native acquisition and preserve the original pending identity,
request charge and uncertainty after an unresolved result or failed cleanup.
Known prelaunch refusal is not an unknown send, a refund or provider
throttling. Persist validated backoff before another eligible operation.
An inventory query and a snapshot query in the same scope cannot overlap or
clear each other's pending state. Existing unresolved-query recovery stays
explicit and owner-governed.

GraphQL primary backoff withholds queries without prohibiting independently
eligible REST reads; shared secondary backoff withholds both. An older
executing provider, absent query-owner selection or invalid capability refuses
the selected optional profile before credential acquisition. Omitting the
profile retains the current REST behavior and supported rollback path.
Neither switching profile nor restarting the owner erases retained fences.

Keep inventory/member projection, departure reconciliation, fair snapshot
selection, subscriptions and replay under their existing owners. Preserve
retained members across partial inventory. Query results are membership
evidence, never complete PR snapshots or permission to expand enrollment.

## Serial delivery and validation

- [x] Review this proposal before implementation.
- [x] Expand the native provider with the fixed query, typed result, strict
  optional selection and additive capability; retain existing callers.
- [x] Migrate the existing observer/configuration conditionally, including
  shared durable query admission and independently selected scalar snapshots.
- [x] Qualify promoted release and authorized adoption separately: complete
  inventory within the original limits, then return to L1 snapshot freshness,
  slow-target fairness and restart evidence. Do not equate inventory capacity
  with refresh throughput.

Focused source controls must cover the real query/credential/transport
construction with synthetic data; wrong repository and unsupported provider;
empty, exact-cap and capped nonterminal traversals; duplicate PRs/cursors,
changed counts, malformed pages and accepted-prefix retention; oversized
capture, expiry, quota exhaustion and scoped/unscoped GraphQL errors; no
automatic retries or REST fallback; old/new capability and parser behavior;
and observer serialization/projection with restart, interrupted acquisition,
shared-secondary holds and retained unresolved history. Provider/installed
timing and full-population evidence remain separate from unit results.

## Journal

### 2026-12-08 - Proposal accepted

PR [#15890](https://github.com/ThomasMichon/copilot-extensions/pull/15890)
merged after current-head Copilot approval and required checks. The next
slice expands the native inventory provider and its contract while preserving
REST defaults. Observer selection, release, adoption and L1 live evidence remain
separate, unresolved gates.

### 2026-12-08 - Native provider prepared

The native expansion adds `--query-profile compact-v1`, a passive executing
capability and a distinct result while leaving unselected REST callers
unchanged. The fixed repository query shares typed per-send credential,
transport and backoff handling with snapshot queries. Accepted-prefix
retention, exact-cap/empty completion and query uncertainty remain explicit.
The [provider contract](../../../plugins/agent-worktrees/docs/compact-github-inventory.md)
records selection and caller-owned persistence requirements.

The focused contained packet passes 189 tests, including the actual CLI and
synthetic credential/native children, malformed and partial pages, throttling,
expiry, capture limits and legacy inventory/snapshot compatibility. Cleanup
was verified. This is local source qualification, not a released provider,
observer migration, live query or L1 completion.

The admitted typing cohort passes. All seven changed Python files also pass
whole-file strict checking for Linux and Windows against a clean materialized
consumer. After making the optional CLI's page-size argument explicit for
typing, its contained parser/legacy-inventory packet passes 95 tests with
verified cleanup. Documentation and install-contract checks pass; no runtime
or observer selection changed during qualification.

### 2026-12-08 - Native provider merged

PR [#15892](https://github.com/ThomasMichon/copilot-extensions/pull/15892)
merged after current-head Copilot approval and required checks. Primary-limit
headers remain effective even when an HTTP-success body's quota is malformed,
without discarding a separately valid current page. Focused provider controls
pass 100 tests after that correction, and both changed files pass strict Linux
and Windows typing. No deployed selection changed.

The next slice migrates Core consumption and local configuration independently
of snapshot batching. It reuses existing account/API admission; released
compatibility, authorized adoption and the full observation readiness gate
remain open.

### 2026-12-08 - Consumer prepared

The optional Core reader and local configuration reuse the existing admission
row while leaving scalar snapshots independently selectable. The observer,
admission and compatibility packet passes 90 tests; the final focused reader
packet passes 14, including delayed cleanup, an unknown later send, prefix
refusal and a real native child. Service configuration passes 22 focused tests.
All nine changed Python files pass whole-file strict Linux and Windows checking.
Lint, documentation consistency and install-contract checks pass. These are
source controls, not release, installed adoption or full-population evidence.

### 2026-12-08 - Consumer merged

PR [#15895](https://github.com/ThomasMichon/copilot-extensions/pull/15895)
merged after current-head Copilot approval and required checks. Compact
inventory reuses the existing account/API query admission while scalar and
batch snapshots stay independently selectable.

### 2026-12-09 - Released and adopted

Normal promotion [#15900](https://github.com/ThomasMichon/copilot-extensions/pull/15900)
released the provider and consumer. One explicitly authorized consumer
deployment then selected the compact profile without raising its page, member,
deadline or capture limits. Its first traversal completed in two pages, and
accepted membership equaled the provider's open total of 82 PRs.

Inventory completeness did not make snapshots fresh. Shortly after adoption,
only 19 of 82 members had a snapshot younger than two hours, under scalar
snapshots that spend about a dozen REST requests per PR. L1 therefore returns
to batched snapshots and their
[App-free check identity](native-github-snapshot-batches.md#proposed-app-free-check-identity).
