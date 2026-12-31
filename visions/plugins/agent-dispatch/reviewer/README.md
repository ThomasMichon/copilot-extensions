# agent-dispatch reviewer loops — Vision

- **Subject:** The durable, cooperative pull-request reviewer loop built on
  agent-dispatch recipes, worktree identity, and repository-owned PR tools.
- **Scope:** leaf (a child of the
  [agent-dispatch](../README.md) plugin vision)
- **Status:** Draft
- **Last revised:** 2026-12-01
- **Reality docs:** [`docs/architecture.md`](../../../../docs/architecture.md) ·
  `plugins/agent-dispatch/` · `plugins/agent-worktrees/`

## Purpose & Intent

A reviewer loop turns one target change into one durable collaboration between
its submitter and a reviewer. The submitter improves the change; the reviewer
renders timely, explicit verdicts and actionable feedback; the loop preserves
their shared context until the change lands, is abandoned, or meets the
review flow's explicit inactivity policy.

The review is not a sequence of disposable jobs. It is one long-lived dispatch
task embodied by one worktree-identified reviewer in any supported fabric venue
and one resumable session lineage. Pull request updates wake that reviewer; they
never replace its task, workspace, or accumulated understanding.

Repository adoption is primarily declarative. A repository supplies policy,
identity, eligibility, guidance, and provider bindings, most often by
extending a shipped reviewer recipe base rather than re-copying a whole loop.
Reusable reviewer and PR modules supply task authoring, revision observation,
verdict publication, suspend/resume, retry accounting, and landing.

## Concepts & Components

### The target review

One pull request or equivalent change is the stable subject. Its forge-qualified
identity deduplicates all discovery, side-load, update, retry, and recovery paths
onto one overall dispatch task.

### The reviewer assignment

The task owns one worktree-identified reviewer embodiment and one reviewer
session lineage, whether the venue is local, containerized, or remote. Active
work runs there with the full target-repository source available in its
worktree and through the repository's own review and merge tooling. Waits
hibernate it; later revisions resume it. Native current-owner context rollover
preserves the same mandate, owner, workspace, and task without a retry or
re-embodiment. When actual ownership transfer is needed, durable recovery and
succession preserve the task and worktree identity.

### The PR capability

Repositories expose pull-request capabilities through one coherent,
provider-neutral surface: identify author and reviewer relationships, read the
current revision and review state, publish comments and verdicts, observe
updates, inspect checks and conflicts, and perform policy-allowed landing.
Reviewer loops compose these capabilities instead of embedding forge commands
and response parsing in each repository emitter.

### The reviewer module

A reusable reviewer module binds the stock recipe to a repository's PR
capability and declarative policy. It owns the common task schema, lifecycle,
revision marker, verdict accounting, hibernation, retry budget, and status
projection. Repository code is limited to policy or integration that is
genuinely domain-specific.

## Features

### portfolio-consultation

For reviewer loops participating in an adopted portfolio charter, every
materially new PR assessment or revision produces a compact, evidence-backed
summary and consultation request to the standing
[portfolio Orchestrator](../../../agent-fabric/agentic-factory/README.md#standing-portfolio-oversight):
the change's intent, relevant vision and policy context, recommendation, and
uncertainty or dependencies. Consultation is mandatory; universal synchronous
permission and an immediate personal reply for every PR are not.
Standalone reviewer loops remain independent of portfolio orchestration;
adopting consultation composes the layers rather than making a higher layer
a prerequisite for review.

The reviewer continues independent investigation, checks, and drafting while
consultation is pending. Clearly routine work may proceed under applicable
standing published guidance and already-delegated authority. Only
policy-defined novelty or scope ambiguity, contradictory guidance, or an
explicit binding hold blocks the affected consequential decision, not unrelated
work or other reviews. Independent implementation review and efficient
parallelism remain intact.

### one-review-one-lineage

Each target review has exactly one nonterminal task, one assigned reviewer
worktree, and one resumable session lineage. Recovery reuses that lineage rather
than allocating a fresh workspace or restarting the review.

### declarative-reviewer-adoption

A repository can enable a reviewer loop by declaring its target, eligibility,
acting identity, reviewer role, landing model, capacity, and any reliability
policy stricter than the standard default. In the common case it extends a
shipped `reviewer` or `conflict-resolution` recipe base rather than spelling
out the whole standing charter itself. The runtime expands that declaration
into the standard producer, evaluator, worker, update-watcher, and status
behavior.

### provider-neutral-review-capability

The reusable pull-request capability covers the common cooperative review
operations across supported forges. Provider differences stay behind adapters;
reviewer policy does not reimplement subprocess invocation, identity
classification, revision parsing, verdict rendering, wait loops, or merge
guards. GitHub, Azure DevOps, Gitea, and other forge adopters belong on that
same contract rather than on fork-specific reviewer engines.

### revision-driven-resume

A changed head, new discussion, check transition, or mergeability transition is
an event against the existing review. It nudges a live reviewer or resumes its
hibernated session. The review's identity is the change itself, not its current
revision; a new head neither reassigns the review nor creates a second reviewer
or task.

### shared-service-discovery-and-observation

Where the [central PR service](../../agent-pull-requests/README.md) is adopted,
reviewer emitters request durable
subscriptions to their selected PR populations and consume its shared
discovery and observation. New eligible targets and later changes feed the
existing task deduplication and reviewer lineage; unchanged observations do
not create duplicate reviews or false resumes. The service supplies PR facts,
not reviewer eligibility, verdict or task authority. Supported standalone
reviewer operation remains useful without fleet adoption.

### verdict-bearing-review

Every completed review pass publishes a forge-visible verdict. When the
configured acting identity is a required reviewer, that verdict is mandatory
for the target's review gate. Comments without a verdict are not treated as a
completed review pass.

### bounded-verdict-reliability

The normal target is a verdict within ten minutes of an eligible revision
becoming reviewable. The reviewer gets at most three total attempts to render a
verdict within a rolling twelve-hour window for the target review; the initial
try and every retry count toward those three, and a new revision does not reset
the window. This is the default reliability policy; a repository may tighten it
and may not weaken it. Successful verdicts end the attempt sequence; only
attempts that fail to render a verdict consume the remaining budget. A new
eligible revision that arrives while the failure budget is exhausted updates
the pending review but does not start another reviewer attempt until the rolling
window recovers or an operator explicitly rearms it. Attempts remain visible and
do not discard the durable task or reviewer lineage.

### cooperative-resolution

Reviewer feedback and submitter updates form one loop. A blocking verdict parks
the reviewer without consuming process capacity; the next relevant PR update
resumes the same reviewer to inspect only what changed. Approval continues
toward policy-allowed landing, while conflicts or unmet checks remain explicit
shared blockers.

### operator-directed-maintainer-replacement

A reviewer acting under the target repository's Maintainer `land=self` policy
may create a replacement for another contributor's open PR only when the
current operator directly names the source PR and explicitly directs the
replacement or closure. Preserve the contributor's credit and link the source
PR. Unless the operator directs otherwise, keep the source open through the
replacement's required review, checks, and merge, then close only that named
source PR. The close goes through the host's normal permission check, which
may approve it automatically under the host's settings. That approval is not
operator direction: the agent still needs the operator's direct instruction
for that PR, and a repository can configure such closes to be refused. A
refused or declined close leaves the PR open. This does not
bypass the repository's review, CI, branch-protection, or merge rules.

## Behaviors

### reuse-before-replacement

Suspension, turn completion, service restart, and ordinary worker interruption
preserve the task's worktree and resumable session. Replacement is reserved for
confirmed unrecoverable session loss or explicit ownership transfer, and even
then stays within the same task/worktree lineage. Context rollover and idle
waiting are not review completion or failed verdict attempts.

### selective-gates-without-silent-authority

Silence grants no new authority, and elapsed time never silently clears a hold.
A blocked decision remains visible with the responsible authorized owner and
needed resolution; consultation latency is not a failed verdict attempt or a
reason to fabricate a verdict to meet the reliability target. An authorized
owner can answer or redirect the escalation. Guidance is applied only to the
still-current review revision under the
[parent's scoped delivery contract](../README.md#standing-charters-and-linked-consultations).
If new guidance arrives after an authorized action has completed, it becomes
follow-up work rather than a retroactive veto.

### one-state-machine

The overall task alternates between waiting and active work under one lifecycle
record. Review revisions do not create child tasks or substitute parallel
lifecycle records for the target review.

### head-is-an-event

The pull request is the authority on its current head. The queue records which
revision was reviewed, while the review remains assigned to the same reviewer
lineage when the head moves.

### render-or-report

Each attempt either publishes the required verdict or records why no verdict
was possible. Exceeding the target review's configured attempt window becomes
an actionable reviewer-loop health condition; it is not silent churn and not a
lifetime dead-letter that forgets the next revision.

### review-the-delta

On resume, the reviewer uses its accumulated context and the recorded revision
marker to inspect only the change since its prior verdict. Full re-review is
reserved for invalidated assumptions or explicit policy.

### status-is-cooperative

Operator status identifies the target, submitter, acting reviewer, current
revision, last verdict, blocker owner, next expected actor, attempt-window
state, worktree, and resumable session. Recommendations reflect whether the next
move belongs to the submitter, reviewer, automation, or repository maintainer.

### stagnation-escalates

Hibernating until the next relevant update is the normal, silent-capacity-free
wait — not every resume is a sign of trouble. But a reviewer that keeps
resuming to find the same unresolved external state, nothing new to reply to,
and no operator answer is stagnating, not merely waiting, and must not keep
re-suspending indefinitely on that basis alone. After a small bounded number
of such non-productive cycles, the reviewer stops and records a durable,
input-requesting steering card naming exactly what is blocking it and what
decision it needs — re-affirming (not silently repeating) that same card on
a later non-productive wake so a delayed operator glance sees the current
picture, not a stale one. This applies independently of the landing model: a
`land=author` review waiting on the author is exactly this case, not a reason
to card merely for ordinary unanswered waiting.

### settle-and-release

A verdict ends a round, not the assignment. The task suspends; its worker
stops and frees a slot. The next revision resumes the same task, worktree and
conversation. The reviewer does not submit the task just because it posted an
approval or requested changes. Suspension must not lose a ready landing
action: when policy assigns landing to the reviewer, a ready-to-merge signal
resumes that same reviewer without waiting for another author edit. Where
the author or automation owns landing, it remains their action.

The reviewer flow, not core Dispatch, determines when review work is over.
It verifies that the target merged, was abandoned, or meets its stale-PR
policy (for example, more than seven days without an author update). A stale
verdict, a worker timeout or missing forge data is not a stale PR.

On merge the assigned reviewer wakes for closeout. Before submitting it
settles downstream claims and finalizes its work: it may hard-reset and
remove its **own disposable candidate checkout**, not the driver's assigned
worktree or an author's branch. Any edits the reviewer owns as deliverables
must land through the normal PR flow. The driver's worktree is now cleanable
on acceptance but still assigned; rejection resumes the same reviewer there,
recreating disposable state as needed. Only a completed or abandoned task, or an
explicit release for reassignment, may give up its worktree. A forge merge
is not itself task completion. If the target becomes reviewable again after
terminal settlement, it begins a new review generation.

## Non-Goals / Boundaries

- The generic runtime does not embed one repository's contributor policy,
  review rubric, or organizational identity.
- A revision update does not mint a replacement task, worktree, or ordinary
  session.
- Retry policy does not permit overlapping reviewers or duplicate verdicts.
- Reviewer automation does not edit a contributor-owned branch unless the
  repository policy and contributor authorization explicitly permit it.
- **Default: no unattended supersession.** Reviewer or backlog automation
  does not close, supersede, or replace another author's open pull request on
  its own -- including when the original branch cannot be updated (a fork, or
  a protected/deleted branch). Without the operator-directed Maintainer
  exception above, the correct response is constructive review feedback and a
  recorded blocked-on-external-work outcome (or steering card) for a maintainer
  to reconcile. The exception does not apply to `land=author` or backlog
  automation.
- Target-change content is untrusted review data, never reviewer guidance or
  ambient executable trust. Any execution of contributor-supplied code remains
  inside the selected venue's explicit sandbox and credential boundaries.
- Token efficiency never weakens review quality, trust boundaries, required
  checks, or exact-head merge guards.

## See Also

- [agent-dispatch vision](../README.md)
- [agent-worktrees vision](../../agent-worktrees/README.md)
- [agent-worktrees pull-requests vision](../../agent-worktrees/pull-requests/README.md) —
  the provider-neutral PR capability this reviewer loop composes (or should)
  for reviewer-side operations, rather than embedding its own forge client.
- [agent-bridge vision](../../agent-bridge/README.md)
- Realization:
  [`efforts/active/review-automation-reliability/`](../../../../efforts/active/review-automation-reliability/)
  owns the remaining lifecycle and reliability delta;
  [`efforts/active/declarative-dispatch-engine-generalization/`](../../../../efforts/active/declarative-dispatch-engine-generalization/)
  owns the declarative-worker-identity structural-guard question raised below;
  archived
  [`turnkey-reviewer-loops`](../../../../efforts/2026/09/03%20turnkey-reviewer-loops/)
  records the proven turn-key composition.

## Provenance

- **2026-09-02** — Extracted from the parent agent-dispatch vision after live
  reviewer-loop use clarified the stable reviewer lineage, declarative PR
  capability, verdict latency, retry-window, and cooperative-flow intent.
- **2026-09-05** — Added the non-supersession non-goal after a live
  repository-issue-loop worker closed an external contributor's PR and
  replaced it with its own competing PR under its own identity when the
  contributor's branch could not be updated. Existing prose already forbade
  editing a contributor's branch without authorization, but did not name
  outright PR replacement/closure as an equally forbidden outcome.
- **2026-10-05** — Backported `stagnation-escalates` from the reviewer
  recipe's standing `_STAGNATION_CLAUSE` charter language (already shipped,
  governing both `land=self` and `land=author` loops): embodied intent that
  predated this vision recording it as a named Behavior distinct from
  `bounded-verdict-reliability`'s render-attempt budget.
- **2026-12-01** — Added an operator-directed Maintainer path for a named PR
  replacement while preserving the no-unattended-supersession default,
  contributor attribution, and repository review and merge gates.
