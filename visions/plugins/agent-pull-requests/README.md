# agent-pull-requests — Vision

- **Subject:** **`agent-pull-requests` (`agent-pr`)** as the sole provider-neutral
  pull-request client for agent session-scoped PR authorship and reviewing,
  backed by a local/federated caching and throttling service and a long-running
  fleet-level PR staleness reminder daemon across GitHub, Gitea, and Azure DevOps.
- **Scope:** leaf (child of [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-21
- **Reality docs:** [`plugins/agent-pull-requests/README.md`](../../../plugins/agent-pull-requests/README.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

Instead of duplicating PR creation, review inspection, thread resolution,
staleness tracking, and merge/watch logic across `agent-worktrees`, review-loop
agents, general-purpose MCP wrappers, and per-forge scripts,
`agent-pull-requests` (`agent-pr`, also reachable as `<repo> pr`) provides one
provider-neutral local PR CLI and federated read/watch service operable with or
without a local checkout.

Success means agent sessions perform both PR authorship and PR reviewing
exclusively through the local `agent-pull-requests` CLI—benefiting from
centrally throttled, cached reads through local-to-fleet service federation
with direct forge reads as an automatic backup—while mutations execute directly
under the session's own authority and notify the cache. As the long-running
daemon, the fleet-level service owns shared observation, subscriptions, and PR
staleness reminders; all other PR usage stays agent session-scoped.

## Concepts & Components

- **Session-scoped local PR CLI (authorship & reviewing):** One read and
  mutation grammar across GitHub, Gitea, and Azure DevOps covering both
  author-side and reviewer-side workflows—PR status, checks and policy gates,
  changed files/diffs, discussion threads, top-level and inline review comments,
  native forge verdicts/votes, thread resolution, and PR lifecycle operations—
  with structured output, dry-run checks, and caller-supplied idempotency keys.
- **In-tool mention & attribution safety:** Outbound titles, bodies, and inline
  replies sanitize unintended `@mentions` and enforce repository attribution
  rules inside `agent-pr` itself—eliminating brittle shell-AST `preToolUse`
  regex blockers (`docs/COMPATIBILITY.md`).
- **Local-to-fleet read cache & throttling service:** Local CLI reads route
  through the local `agent-pull-requests` service, which federates to the
  fleet-level service when configured so forge reads are throttled centrally and
  PR state is shared across sessions and machines. Direct forge reads remain the
  automatic backup whenever federation or the local service is down.
- **Direct session-scoped writes with cache notification:** Session-initiated PR
  writes go directly from the local CLI to the forge under the session's own
  principal and immediately send a refresh notification to the local/federated
  cache so subscribers and subsequent reads converge promptly.
- **Fleet-level watch, subscription & stale-PR reminder daemon:** The
  long-running fleet service owns shared polling/webhook observation, wakes
  waiting authors, feeds
  [`agent-dispatch` reviewers](../agent-dispatch/reviewer/README.md), evaluates
  configurable author-wait staleness thresholds with role-based exclusions,
  posts durable in-PR `@mention` comments as the default reminder channel, emits
  reminder events for downstream notification consumers, and honors
  [compact comment provenance](../../harness-guidance/README.md#compact-forge-comment-provenance)
  and [startup recovery](../../installer/README.md#apps-start-and-recover-before-they-hand-off).

## Features

### Complete session-scoped authorship and reviewer tooling

Both PR authors and PR reviewers execute their entire forge interaction through
the local `agent-pull-requests` CLI without falling back to general-purpose MCP
query agents or ad-hoc forge CLIs. Reviewer workflows have first-class access to
PR metadata, revision/iteration lineage, checks and native policy evaluations,
changed files and reviewable diffs/content, discussion threads, inline file/line
comments, all native forge verdict/vote levels, and thread status updates.

### Federated read caching and throttling with direct-read backup

Routine PR reads from the local CLI pass through the local service and, when
federated, the fleet-level cache so concurrent sessions share observed state and
respect forge rate limits. The service caches learned PR data across every read
facet (`status`, `checks`, `threads`, `diff`, `file`, and `bundle`):

- **Immutable revision artifacts** (`diff` keyed by `(head_sha, base_sha, paths)`
  and `file` blobs keyed by exact commit SHA and bounds) are reused directly on
  repeat reads of the same revision without refetching blobs from the forge.
- **Mutable PR facets** (`status`, `checks`, `threads`) are cached with observed
  revision metadata (`head_sha`, `iteration_id`, `updated_at`) and bounded TTLs,
  invalidated immediately on local writes, and refreshed incrementally with
  thread-level delta tracking rather than forcing redundant full-PR fetches.

If the federated master or local service is unreachable, degraded, or does not
cover a target, reads degrade seamlessly to direct forge requests rather than
blocking agent work. See
[PR state caching configuration](../../../plugins/agent-pull-requests/docs/configuration.md#pr-state-caching)
for runtime TTL, persistence, forced-refresh flags, and invalidation semantics.

### Direct session-scoped writes with cache refresh hints

Author and reviewer mutations never require routing ordinary session write
credentials through the federated read service. The local CLI performs the write
directly against the forge, verifies expected head/candidate guards where
requested, and notifies the cache service so cached snapshots and active
subscriptions refresh promptly.

### Pluggable repository policy rules and extensions

Core forge drivers (`github`, `gitea`, and `azure-devops`) stay generic and
provider-neutral inside `agent-pull-requests`, while repositories and downstream
harness plugins supply organization- or repository-specific status-policy
semantics through a clean policy-extension seam:

- **Declarative `pr.observation.policy_rules`** classify native status and
  branch-policy contexts as `human`, `composite`, `informational`, `advisory`,
  or `blocking`, separating human-only completion gates and composite
  aggregators from code-actionable blockers.
- **Executable `pr.observation.policy_extensions`** (configured in trusted
  control-plane, plugin, or machine-local configuration) receive a secret-free
  normalized JSON snapshot of PR status, checks, requirements, and reviewers on
  stdin and emit structured `classifications`, `gates`, `barriers`, and
  `warnings` without embedding proprietary compliance rules in
  `agent-pull-requests`. Extension failures remain explicit and fail closed.

See the authoritative
[configuration and policy-extension protocol reference](../../../plugins/agent-pull-requests/docs/configuration.md#pluggable-pr-policy-rules-and-extensions-probservation)
for field schemas, layer provenance/trust rules, timeout defaults, and JSON
request/response contracts.

### Native stale-PR reminders owned by the fleet-level daemon

As the sole long-running PR daemon, the fleet-level `agent-pull-requests`
service tracks open PRs waiting on author action (standing change requests from
accountable reviewers, merge conflicts, or actionable author holds) across
configurable per-repository milestone thresholds and role-based author
exclusions (such as excluding repository maintainers and the observing
identity). It posts structured, attributed in-PR `@mention` comments carrying a
canonical durable milestone marker—making the PR conversation itself the
cross-host source of truth—and publishes durable reminder events on its
continuing subscription stream for optional downstream notification sidecars.
Session-scoped agents and reviewer loops do not sweep repositories or schedule
staleness reminders.

## Behaviors

### Session-scoped authority vs. daemon-scoped reminders

Every PR mutation other than fleet-owned staleness reminders is scoped to the
invoking agent session's identity and authorization. Read-only PR observation in
the fleet service remains strictly isolated from comment-posting authority:
enabling in-PR stale reminder comments requires an explicit, separately scoped
write credential and opt-in repository configuration; omitting it keeps the
fleet service strictly read-only while still serving cached reads and emitting
reminder events to subscribers.

### Highest-due milestone, backlog protection, and self-echo immunity

For any waiting period, at most one reminder is emitted per milestone, and a PR
that crosses multiple thresholds receives only its highest due milestone rather
than a burst of catch-up comments. An explicit activation boundary protects
pre-existing backlogs when reminders are first enabled. Before posting, the
service checks conversation history for its canonical milestone marker so state
or host loss never causes duplicates, and reminder comments are recognized as
self-echoes that never reset the waiting clock.

### Honest cache degradation

When a read falls back directly to the forge because federation or the local
service is unavailable, the CLI stays functional and makes the read transport
observable rather than silently serving expired cache data as live truth.

## Non-Goals / Boundaries

- **Worktree claim ledger stays in `agent-worktrees`:** `agent-pr` executes PR
  operations and reports terminal state (`merged`/`closed`), while
  [`agent-worktrees`](../agent-worktrees/pull-requests/README.md) owns the local
  worktree finalization obligation gate.
- **No general-purpose forge/platform queries:** Non-PR platform queries (work
  items, pipelines, wikis, board management, arbitrary org queries) belong in
  general-purpose platform adapters, not in `agent-pull-requests`.
- **No organization-specific messaging or corporate directories:** Chat systems,
  enterprise mail relays, directory alias maps, and employer outreach policies
  belong in downstream notification consumers, never in `agent-pull-requests`.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Machine Fleet](../../machine-fleet/README.md)
- Related visions: [agent-dispatch](../agent-dispatch/README.md) · [Reviewer](../agent-dispatch/reviewer/README.md) · [Worktree PR gate](../agent-worktrees/pull-requests/README.md)

