# Compact GitHub inventory

The optional `compact-v1` profile adds repository-only GraphQL membership
reads to the existing [native inventory operation](pr-observation.md).
It does not select snapshot batching, enroll a repository or start a watcher.
Omitting the profile preserves the REST invocation, defaults and version-1
result. No old form is deprecated.

## Select support before invocation

Read `pr-watch inventory --contract --json` from the exact executing native
runtime. Its optional `inventory_query` member declares
`agent-worktrees.pr-inventory-query/v1`, the `--query-profile` option and
supported profile `compact-v1`. Existing callers can ignore that additive
member. Missing, malformed or unsupported metadata means the optional profile
is unavailable; do not send new syntax and then replay REST after a failure.
A provider rollback remains compatible with unselected legacy REST callers.

For an explicitly selected GitHub.com binding and typed credential command:

```text
agent-worktrees pr-watch inventory owner/repository \
  --config <absolute-selected-config> \
  --credential-command '<trusted-absolute-command-JSON-array>' \
  --query-profile compact-v1 --page-size 50 --max-pages 4 --max-pulls 200 \
  --seconds 60 --json
```

The selected file must name provider `github` and API base
`https://github.com` or `https://api.github.com`. Enterprise endpoints, other
providers and the Gitea-only account guard refuse before credential acquisition.
Unknown options and abbreviated options remain errors. Discovery itself
refuses a selected query profile and acquires no credentials.

## Query and transport boundary

The source-owned query reads one `repository(owner, name)`, its `nameWithOwner`,
and open `pullRequests` in ascending creation order: `number`, `state`,
`totalCount` and `pageInfo`. It also reads `rateLimit` cost, remaining points
and reset time. Repository names, page size and bounded cursors are variables,
never query text. There is no organization enumeration, check-suite App,
review, check, body, diff or source traversal. Callers cannot supply a query,
fragment, mutation or destination.

The profile always uses the existing fixed `https://api.github.com/graphql`
sender, independently of the legacy REST `--http-profile` default. Each page
acquires and validates fresh typed `observe` credentials for the exact
repository and API. Authorization and query data travel through curl stdin,
not argv or a token environment override. The fixed sender disables default
curl configuration, proxying, redirects and retries, requires HTTPS and
HTTP/1.1, and bounds capture to 1 MiB including headers. An expired credential
or elapsed operation deadline cannot publish the current page.

Page sizes remain `1..50`, pages `1..20` (default 4), members `1..1000`
(default 200), and the whole operation at most 60 seconds. Each request asks
for at most the remaining member capacity. The query has one bounded PR
connection, a conservative 64-node maximum and an expected cost of exactly one
primary point. Invalid or stale quota evidence refuses that page.
These are provider maxima, not permission to increase an adopter's limits.

## Result and completeness

Selected calls emit schema `agent-worktrees.pr-inventory-query`, version 1,
with `profile: compact-v1`. The result includes:

- Repository/provider/API/endpoint identity and the selected limits.
- `outcome` (`complete`, `partial`, `unavailable`), accepted `numbers`,
  accepted `pages`, consistent `total_count` or null, and sanitized `error`.
- The latest validated `quota`, optional `backoff`, `query_attempts`,
  `credential_acquisitions` and `validated_primary_points`.

Positive distinct PR numbers, open state, repository identity, page cardinality,
stable total count and advancing bounded cursors must agree. Any GraphQL error
rejects the current page, even when some data is present. A later bad page,
transport failure, throttle or cap preserves accepted earlier membership but
cannot establish completeness. Failed pages do not alter accepted traversal
state. Errors never copy provider messages or credential material.

A terminal page with accepted membership equal to its consistent total proves
a complete traversal. Empty repositories and terminal results exactly at the
member cap are complete; nonterminal results at a page/member cap are partial.
Pagination is not an atomic forge snapshot during concurrent PR changes.
Inventory membership never proves a complete or fresh per-PR snapshot.

## Caller accounting and recovery

The native operation is finite and stateless. Its caller owns durable
account/API-scoped query admission, pending identity, shared request charges
and backoff persistence. The capability explicitly requires that persistence;
this provider expansion does not migrate an observer or create another ledger.

Validated primary exhaustion returns a `graphql-primary` hold while retaining
any valid current page, including a complete terminal page. Retry-After or
secondary throttling returns a `shared-secondary` hold. The caller must persist
holds before another eligible operation: primary holds block queries, whereas
shared secondary holds also block REST. Request allowance, primary points and
secondary throttling are independent constraints.

Attempts/acquisitions are not proof of physical sends or refunds. Native child
cleanup uncertainty propagates rather than becoming an ordinary unavailable
result. The caller retains its original pending operation and charge until its
own supported reconciliation resolves them. Switching profile or restarting
does not clear durable fences. There is no automatic retry or REST fallback.

Source controls exercise the real CLI, credential child and fixed transport
construction with synthetic provider data. They do not qualify a deployed
curl binary, credential issuer, live timing or complete population freshness.
