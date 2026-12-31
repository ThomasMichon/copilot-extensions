# Cache-only reviewer action queries

The optional reviewer view extends the existing
[local repository service](LOCAL.md), not its credential, acquisition or
publication authority. It uses the same ReplayStore transaction, observation
cycle, private Unix ingress and local client. Queries do not fetch a forge,
claim tasks, post feedback, advance delivery or write handled state.

## Select and discover support

Set `"reviewer_actions": true` in the trusted `repository-local/v1` host
configuration. The default is false. Parsing remains passive; this is not a
service launch, provider qualification or deployment grant.

The distinct generation-three `repository-filtered/v1` profile remains
unchanged and does not advertise reviewer actions. Selecting this view with
filtered storage refuses before acquisition or state adoption; the query
cannot bypass a registration's filtered visibility through the broader
repository route.

The running target's capabilities then include `reviewer_actions` with
protocol `agent-pull-requests.reviewer-actions/v1`, storage
`repository_activity_version:1`, operation `next-actions`, `effects: none`
and `forge_reads: false`. Its `page_cursor: projection-sha256` support qualifies
the continuation fence. Clients discover this actual support before using the
operation. Older hosts or an unselected profile refuse; there is no fallback
to direct provider reads, another account or the optional protected
workspace/feedback readers.

```text
agent-pull-requests-service next-actions --socket /data/pr-cache/local.sock --namespace installation-a --target example-gitea --reviewer reviewer-a --limit 16
```

The corresponding HTTP operation is
`POST /v1/repositories/TARGET/next-actions` under the existing cache request
envelope and OS-admitted principal/target/consumer binding. Its request requires
`reviewer`; optional fields are `after`, `limit`, `cursor` and
`max_age_seconds`. Select the actual acquired actor login, including a GitHub
App's `[bot]` suffix; aliases are not substituted. `after` is an action-list
offset, not a PR number. Pages
contain at most 16 actions; the freshness default is 1,800 seconds, selectable
in 1..86,400. A nonzero `after` requires the returned `cursor`, a fingerprint
of the actual ranked view and its scope/options. Eligibility changes from
expiry, snapshot failure/recovery or ranking changes reject continuation before
applying the offset, even when no durable event was emitted. Ordinary clock
movement with an identical eligible view does not invalidate it.

The separate numeric `event_cursor` retains the durable event position.
The projection fingerprint is not an event ID, delivery position, ACK or
authority. A changed view requires restarting the query, not silently merging
different positions or inventing a new continuing registration.

## Operator audit

Every continuing repository target also advertises `audit` with protocol
`agent-pull-requests.repository-audit/v1`, `effects: none` and
`forge_reads: false`. It is a read-only view of what the cache holds and
concludes, for an operator audit pane. It never acquires, registers, delivers,
acknowledges or claims anything:

```text
agent-pull-requests-service audit --socket /data/pr-cache/local.sock --namespace installation-a --target example-gitea --number 7 --reviewer reviewer-a
```

`POST /v1/repositories/TARGET/audit` takes optional `number`, `reviewer` and
`max_age_seconds`. Every result has the repository identity, event cursor,
retention floor, inventory status and member count. It also lists the calling
consumer's own registrations, with an opaque registration hash, status, expiry,
delivered/acknowledged positions, pending retained events and an explicit
`gap` when acknowledgement is behind retention. Other consumers' registrations
appear only as counts by status. Raw registration and request IDs are never
returned.

With `number`, the result adds that pull's observed record: membership,
observation time, snapshot error, selected head/base/author/state facts,
review summaries and the cached `candidate`/`conflict` causes. An unobserved
number reports `not_observed` rather than an empty record. A `reviewer`
requires `number` and the selected activity storage; it adds the same ranked
`next_actions` rows and `unavailable` reasons for that pull that `next-actions`
would return, with the page cursor.

An observed pull also carries `pull.perspectives.author` (root-qualified,
distinct from the `pull.facts.author` login): the author's single next action
derived from the cached facts alone, with `action`, `reason`, `actor`,
`actor_role: author` and the cited review `evidence` (`id`, `user`, `state`, `commit_id`).
Actions are `none` (merged or closed), `rebase` (conflict), `mark_ready`
(draft), `address_review` (changes requested on the current head),
`re_request_review` (changes requested only on an earlier head), `fix_checks`,
`await_review`, `await_checks` and `merge_consent` (approved on the current
head with checks complete and explicitly successful). Each reviewer's latest standing verdict counts;
comments, pending and dismissed reviews and the author's own reviews do not.
Missing review coverage, author or ordering evidence, or a failed latest
refresh, or an observation outside the `max_age_seconds` freshness window
(default 1800), reports `unknown` with a reason, never a guessed action.

The capability lists the supported per-PR `perspectives`.

## Dispatcher worklists

Activity-enabled targets separately advertise
`agent-pull-requests.repository-worklists/v1`: `effects: none`,
`forge_reads: false`, `page_cursor: projection-sha256` and author/reviewer
roles. Clients refuse this operation when the running peer omits that
capability; the audit protocol alone does not imply worklist support.

```text
agent-pull-requests-service worklists --socket /data/pr-cache/local.sock --namespace installation-a --target example-gitea --role author
agent-pull-requests-service worklists --socket /data/pr-cache/local.sock --namespace installation-a --target example-gitea --role reviewer --reviewer reviewer-a
```

`POST /v1/repositories/TARGET/worklists` requires `role` (`author` or
`reviewer`). The reviewer role requires an explicit `reviewer`; the author
role rejects it. Both `worklists` and `next-actions` accept optional
`exclude_authors` (CLI `--exclude-author <login>`, repeatable, up to 64 unique
forge logins) to exclude PRs whose known author matches case-insensitively (for
example, excluding other maintainers in a maintainer-role view); unknown-author
PRs stay `unavailable`, and the canonical exclusion list participates in the
projection `cursor`. A scope is the admitted repository identity, including its
provider, endpoint, account and namespace, not all repositories or all
possible reviewers. No registration, task assignment or execution authority
is created.

The result groups current member PRs into `actors`, each with `actor`,
`actor_role`, page-local `items` and its scope-wide `next_action`. Actor
logins are grouped case-insensitively. A null actor means that the cache
cannot attribute the item. The top-level `next_action` is the dispatcher's
first actionable item across the complete scope, not merely this page.
Waiting, unavailable and no-action items remain visible but are never
selected as dispatch recommendations. Reviewer worklists preserve the
existing reviewer ordering; an author rebase becomes `await_author` rather
than reviewer work.

Author worklists reuse the per-PR author decision and shared attention
ranker. Their priority bands are rebase (60), failed checks (50), review
response/re-request (40), draft readiness (30) and merge consent (20).
Age adds one point per 300 seconds from the retained conflict/candidate
cause, or the observation time when no cause is available. This is display
ranking, not a claim that the cause timestamps when every author action
first became necessary. Candidate identities and observation provenance
remain attached to the advice.

The full-scope `counts` distinguish `actionable`, `waiting`, `unavailable`
and `none`; `total` includes every current member. `coverage: unavailable`
distinguishes unknown, incomplete or expired inventory from a genuinely
complete empty scope. It suppresses all dispatch recommendations, even when
some retained PR facts are fresh. Per-PR freshness defaults to 1800 seconds
and can be selected with `max_age_seconds` (1-86400).

Pagination uses `after` (zero-based position, initially 0), `limit` (1-16),
`cursor`, `returned`, `more` and `next_after`. Each item carries its global
`position` so callers can reconstruct the order across actor groups.
Continue with the returned cursor and next position; a scope, observation,
freshness or ranking change refuses continuation and requires a fresh page.
Actor recommendations remain scope-wide even on later pages. Responses
share the existing 1-MiB envelope budget; an item that cannot fit is an
explicit error, never an empty page that loops forever. Audit and worklists
read the same cache and make no provider calls.

## Evidence and action ownership

Each result retains the full repository identity, reviewer, consumer, event
cursor, current inventory status, `next_actions` and explicit `unavailable`
reasons. Action rows retain full head/base candidate IDs, causing event and
original pending time, observation/expiry, actual selected review metadata,
`review_basis` (`observed-before-candidate`, established either by prior cache
observation or by verified transient PR commit ancestry `commit_shas` ending at
`head_sha` without changing the persisted `repository_activity_version:1`
envelope), priority and independent attention reasons.

The existing pure attention owner projects and ages the queue:

- `initial_verdict/author_create` requires qualified history with no submitted
  verdict from the selected reviewer. Draft and `REQUEST_REVIEW` records are
  not submitted verdicts.
- `new_verdict/author_update` requires the current submitted review set to have
  been observed before a later cached candidate transition, with no review
  matching the current head. Inequality or reported review timestamps alone
  do not prove this order: a newly observed record is
  `review-order-unavailable`, including an older draft submitted later during
  non-atomic acquisition. Returned `review` metadata is a supporting record,
  not a claim that its reported timestamp proves the latest submission.
- `rebase/stale_branch` is an author-owned conflicting-candidate action. A
  reviewer-facing recommendation does not authorize the reviewer to rebase;
  independent review reasons remain visible.

Terminal, draft and self-review interests do not become reviewer actions.
Missing author/candidate identity, incomplete history, invalid reviewer
timestamps and stale/unavailable evidence remain explicit. Blank submitted-review
actors make the review evidence unavailable; actorless draft/request records
remain non-verdicts. A review matching
the current head alone does not establish its reviewed base: an `APPROVED` or
`COMMENTED` current-head verdict reports `reviewed-base-unknown`, not
fabricated handled feedback, whereas an undismissed `REQUEST_CHANGES` /
`CHANGES_REQUESTED` verdict on the current head places the PR in `waiting`
(`changes-requested-on-head`) because the reviewer is waiting on the author
regardless of base drift.
An absent, empty or whitespace-only author remains `author-unavailable`,
including for author-owned rebase recommendations; it cannot establish that the
selected reviewer is a different actor.

Dismissed submitted records are never current-review or causal evidence. When
no independently qualified undismissed verdict remains for the selected reviewer
and any dismissed record matches the current head, the unchanged
unavailable-item shape reports `reason: review-dismissed`. When all dismissed
records have valid metadata and belong strictly to earlier commits
(`commit_id != head_sha`, such as stale approvals auto-dismissed on an author
push), no active verdict exists on the current head and the reviewer receives an
`initial_verdict` action (`review: null`) so the PR is not stranded.
With complete, valid history, distinct undismissed verdicts can independently
supply the existing current-head or observed-before-candidate basis. Every
qualifying undismissed signature must belong to the original candidate basis
for a follow-up; a newly observed verdict cannot borrow an older dismissal's
position. Current-head `APPROVED`/`COMMENTED` matching still reports
`reviewed-base-unknown`, while current-head `REQUEST_CHANGES`/`CHANGES_REQUESTED`
reports `waiting` (`changes-requested-on-head`).
Malformed selected-reviewer metadata remains `review-activity-unavailable`,
including malformed dismissed history or a review ID reported as both dismissed
and undismissed. The query preserves cached records and
signatures and never turns a dismissal into initial-review evidence.
The known native `DISMISSED` state is accepted for metadata validation only;
neither its original verdict nor an evidence signature is inferred.
Consumers must retain unavailable coverage regardless of
the reason string; reasons are explanatory, not an exhaustive action enum.
Independent author-owned rebase recommendations and higher-priority missing
or stale evidence keep their existing behavior.

Body-only/prior Gitea readers leave `reviews_complete` unknown because hidden
pending drafts can create empty intermediate pages. An explicitly selected native
reader can instead supply qualified authoritative pagination evidence through
the [native coverage contract](../../plugins/agent-worktrees/docs/pr-observation.md).
This query never infers that support from a package version or an empty array.
Synthetic tests with explicit complete evidence establish query mechanics, not
qualification of a particular installed provider. Conversation-only follow-up
causes, round-robin/Dispatch activation and observational
provider comparison also remain separate exits.

## Bounded read diagnostics

The local foreground host enables the dedicated
`agent_pull_requests.reviewer_reads` Python logger while reviewer actions are
selected. It writes one JSON line per admitted `next-actions` read or existing
SSE sample to the foreground owner's stderr. An embedding uses the same
`hosting.run` lifetime, including shared-handler cleanup; the process supervisor
owns capture and retention. There is no separate file, exporter, timer or poller.

Records use schema `agent-pull-requests.reviewer-read`, version 1. They include
the configured target, repository-key digest and requested reviewer; requested,
projection and event cursors; inventory outcome/age; returned PR/head/base,
action/reason and unavailable PR/reason summaries. At most eight entries from
each list are included, with counts and a truncation flag. An empty successful
projection is distinct from stale/unavailable evidence and a failed read.
Failed reads keep unavailable cursor/age fields null, not invented or
re-queried. Request validation performed solely to construct an SSE selection
does not emit a read record; transaction-lock retries produce one final record.

`outcome: projected` means the admitted cache read completed, not that bytes
reached a consumer, work was handled or a delivery was acknowledged. A later
disconnect or response-budget refusal can still prevent delivery. Pre-admission
refusals are not cache reads and do not produce this trace. Failed reads use a
fixed diagnostic rather than exception text. Summaries omit request/response
bodies, titles, review/comment content, principals, consumers, registrations,
transport headers, endpoint URLs and all credential material. Logging failure
does not change read eligibility, results or the original exception.

The foreground handler uses Linux nonblocking writes to its existing pipe or
Unix-stream stderr sink, without changing the caller's descriptor flags. It
retains at most one 4-KiB pending line and makes at most two write attempts per
read. While that line cannot progress, newer diagnostics are dropped; the next
admitted line reports `dropped_reads`. Oversized records and unsupported sinks
are dropped too. Shutdown discards pending diagnostics without flushing or
waiting for a stalled sink. Caller-installed handlers on this dedicated logger
are detached while it is active and restored without closing them afterward.
Sockets are declined when an embedding has configured a default socket timeout:
constructing a Python socket wrapper in that mode could change the caller's
shared flags and wait for readiness despite the nonblocking send flag.
The host does not change that process setting. An interrupted partial socket line is incomplete
evidence, not a valid JSON record. There is no diagnostic worker or drain loop.

Core source support, host stderr configuration, installed package selection and
actual supervisor-captured records are separate evidence. Updating source alone
does not establish that a running service emits these records.

## Local SSE subscriptions

The same selected local ingress advertises `stream` protocol
`agent-pull-requests.repository-stream/v1`. Older or filtered hosts do not
advertise it. The finite Fleet connector does not claim streaming support.
Create or reconcile an ordinary continuing registration first, then use:

```text
agent-pull-requests-service stream --socket /data/pr-cache/local.sock --namespace installation-a --target example-gitea --registration-id REGISTRATION_ID --reviewer reviewer-a --timeout 60
```

`POST /v1/repositories/TARGET/stream` uses the normal admitted JSON envelope.
Its request requires `registration_id` and `reviewer`, with optional `limit`
(1..16), `max_age_seconds` (1..86,400), `seconds` (1..3,600) and `interval`
(1..300). The original ingress admission deadline is an independent ceiling,
including header/body reads, transaction waits, frame writes and cleanup.
The CLI emits JSON objects containing SSE `event`, `id` and `data`.

Each atomic sample projects `status`, `pulls` and `next-actions` from the same
cache transaction. Status includes registration expiry, delivery/ACK positions,
inventory and bounded event identity/kind/PR summaries. Pulls and actions are
bounded first pages with their existing explicit continuation semantics; they
are not a complete unpaginated repository dump. Use the existing query/events
operations for further pages or full retained event facts. A snapshot can be
newer than the accompanying delivery batch; its independent current event and
projection cursors remain visible. Streams reevaluate cached freshness/ranking
without requiring a new durable event and never trigger forge acquisition.
Full samples honor the selected interval even while event delivery is backlogged;
catch-up does not accelerate store validation or view reprojection.

Reconnect with `--last-event-id ID` (HTTP `Last-Event-ID`) and the same
registration, reviewer, page limit and freshness selection. The ID binds that
selection and its delivered event position. Resume emits current first-page
views again, not a replay archive of transient rankings; duplicate delivery is
expected. Missing original registration refuses, changed selection returns 409,
and an unavailable delivery position returns 410. After headers, an equivalent
failure is an SSE error. Recovery is explicit; no new baseline/registration or
expiry renewal is invented.

Writing a frame records delivery only, **never ACK or handled feedback**.
Existing explicit ACK and original-ID replay remain authoritative. Cancellation
or registration expiry cannot admit new event delivery; already delivered
unsettled identities stay protected. Eight shared ingress connections, 1-MiB
frames, 16-MiB streams, 256 chunks and original admission expiry bound slow
consumers. There is one sampled frame set per connection, no unbounded queue.
Disconnect/withdrawal closes admission and joins any started disk operation
before writer release. A premature EOF or cap closure retains IDs and is not
reported as a successful handled action.

## Existing-envelope adoption

Selection adds the orthogonal `repository_activity_version:1` extension to
the existing continuing cache, not another database or cache version. Fresh
provisioning can select it directly. For an existing valid continuing envelope,
foreground startup adopts it atomically under its existing writer lease,
operation lock and lifecycle checkpoint before opening ingress.

Adoption preserves the complete replay/review envelope, subscriptions, original
request and event identities, delivery/ACK positions and retained history.
Prior facts receive unknown activity fields; prior current rows have no
invented cause until a fresh qualified observation publishes one. Unchanged
candidate/conflict refreshes and restart retain their original cause and age.
Bounded content fingerprints retain the submitted records actually observed
and their pre-candidate frontier; they are not handled receipts or reviewed-base
proof. That minimal ordering evidence survives settled event-body retirement
and is retained only for current qualified review history.
The existing cache byte/event bounds still apply.

Old strict readers refuse the adopted extension. There is no implicit
downgrade, recreation, deletion, writer takeover or claim that a package version
proves compatibility. Existing reader/lifecycle exclusion and deployment gates
remain with their owners.

## See also

- [Local configuration, admission and lifetime](LOCAL.md)
- [Round-robin and Dispatch consumer boundaries](CONSUMERS.md)
- [Finite local comparison CLI and independent-reference contract](EVALUATION.md)
- [Repository cache source contract](../../plugins/agent-pull-requests/docs/repository-cache.md)
- [Reviewer feed effort and remaining acceptance](../../efforts/active/durable-pr-watch-delegation/reviewer-action-feeds.md)
