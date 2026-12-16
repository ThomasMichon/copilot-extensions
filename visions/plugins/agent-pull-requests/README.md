# agent-pull-requests — Vision

- **Subject:** **`agent-pull-requests` (`agent-pr`)** as the sole provider-neutral
  pull-request client, centralized watch/review engine, and native stale-PR
  author reminder service across GitHub, Gitea, and Azure DevOps.
- **Scope:** leaf (child of [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-15
- **Reality docs:** [`plugins/agent-pull-requests/README.md`](../../../plugins/agent-pull-requests/README.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

Instead of duplicating PR creation, review inspection, thread resolution,
staleness tracking, and merge/watch logic across `agent-worktrees`, review-loop
agents, and per-forge scripts, `agent-pull-requests` (`agent-pr`, also
reachable as `<repo> pr`) provides one provider-neutral PR client and
centralized watch service operable with or without a local checkout.

Success means open PRs are observed once per repository, waiting authors are
nudged natively without review-loop agents sweeping PRs, and the PR conversation
itself holds durable, provider-neutral reminder state that survives host or
storage loss.

## Concepts & Components

- **Unified provider-neutral PR surface:** One read and mutation grammar across
  GitHub, Gitea, and Azure DevOps supporting structured output, dry-run checks,
  and caller-supplied idempotency keys.
- **In-tool mention & attribution safety:** Outbound titles, bodies, and inline
  replies sanitize unintended `@mentions` and enforce repository attribution
  rules inside `agent-pr` itself—eliminating brittle shell-AST `preToolUse`
  regex blockers (`docs/COMPATIBILITY.md`).
- **Centralized watch & subscription service:** Shared polling and webhook
  observation wakes waiting authors, feeds
  [`agent-dispatch` reviewers](../agent-dispatch/reviewer/README.md), supports
  role-scoped author exclusions, and honors
  [compact comment provenance](../../harness-guidance/README.md#compact-forge-comment-provenance)
  and [startup recovery](../../installer/README.md#apps-start-and-recover-before-they-hand-off).
- **Native stale-PR reminder engine:** Evaluates author-wait staleness directly
  inside the centralized PR service across configurable milestone thresholds,
  posts durable in-PR `@mention` comments as the default notification channel,
  and emits reminder events for optional downstream notification services.

## Features

### Native stale-PR reminders with configurable thresholds

The centralized `agent-pull-requests` service tracks open PRs waiting on author
action (such as standing change requests from accountable reviewers, merge
conflicts, or actionable author holds) and evaluates configurable staleness
thresholds per repository (for example, 1 day, 3 days, and 7 days) alongside
role-based author exclusions (such as excluding repository maintainers and the
observing identity). Reviewer-loop agents do not sweep PRs or schedule
reminders.

### In-PR `@mention` comments as the default, extra-durable channel

As its built-in, provider-neutral reminder mechanism across GitHub, Gitea, and
Azure DevOps, the service posts a structured, attributed comment in the PR
conversation `@mention`-ing the author so native forge notifications reach them.
Each comment carries a canonical durable milestone marker so the PR
conversation itself serves as the cross-host source of truth for whether a
milestone reminder has already been posted.

### Subscription events for downstream notification channels

The service publishes durable stale-reminder events on its continuing
subscription stream so downstream, organization-specific notification services
(such as chat or email sidecars) can deliver companion reminders without
re-polling the forge or re-implementing PR staleness tracking. Downstream
channels can cross-check the PR's durable comment markers while maintaining
their own channel-specific delivery proof.

## Behaviors

### Highest-due milestone and backlog protection

For any waiting period, at most one reminder is emitted per milestone, and a PR
that crosses multiple thresholds receives only its highest due milestone rather
than a burst of catch-up comments. An explicit activation boundary protects
pre-existing backlogs from unexpected comment floods when reminders are first
enabled on a repository.

### Forge durability and self-echo immunity

Before posting a reminder comment, the service checks the PR's conversation
history for its canonical milestone marker so local state loss, container
recreation, or host replacement never causes duplicate comments. Reminder
comments posted by the service are recognized as self-echoes and never count as
new author or reviewer activity or reset the waiting clock.

### Separate observation and comment-write authority

Read-only PR observation remains strictly isolated from comment-posting
authority. Enabling PR reminder comments requires an explicit, separately
scoped write credential and opt-in repository configuration; omitting it keeps
the service strictly read-only while still emitting reminder events to
subscribers.

## Non-Goals / Boundaries

- **Worktree claim ledger stays in `agent-worktrees`:** `agent-pr` executes PR
  operations and reports terminal state (`merged`/`closed`), while
  [`agent-worktrees`](../agent-worktrees/pull-requests/README.md) owns the local
  worktree finalization obligation gate.
- **No organization-specific messaging or corporate directories:** Chat systems,
  enterprise mail relays, directory alias maps, and employer outreach policies
  belong in downstream notification consumers, never in `agent-pull-requests`.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Machine Fleet](../../machine-fleet/README.md)
- Related visions: [agent-dispatch](../agent-dispatch/README.md) · [Reviewer](../agent-dispatch/reviewer/README.md) · [Worktree PR gate](../agent-worktrees/pull-requests/README.md)

