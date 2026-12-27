# Worktree scope, path to finalization and done state

Back to [Monitor agent fleet](../SKILL.md).

A recurring fleet monitor tracks **worktrees**, not machines or live
processes. Its job is to make every tracked worktree progress toward its goal
and reach a clean ending, or stay on its indefinite charter. This reference
defines the target set, the two acceptable endings, the order for resuming
dormant agents and the fleet's done state. It grants no authority: each effect
below still needs the scope the charter records for it.

## Target set

Targets are **every worktree of the monitor's own harness repository that
has an assigned agent and is not finalized**, wherever it runs. Include
running, idle, dormant and crashed worktrees. A dormant worktree is usually
paused to save CPU or memory, or its agent died in a crash; it is still a
target.

- **Machines are a discovery aid, never a filter.** Use the topology manifest
  and transport readiness to find worktrees. No machine, platform or
  reachability boundary removes a qualifying worktree. A worktree on a
  machine the monitor cannot reach stays a target, recorded as
  `unobserved` with the reason and the repair route. It counts against the
  done state. An operator hold on a host limits what the monitor does there;
  it does not remove that host's worktrees from the target set. List them as
  `unobserved` with the hold as the reason.
- **Exclude worktrees created in service of another worktree**: paired
  knowledge or state worktrees, child source worktrees in other repositories
  (including source-only repositories configured with `expose_agent: false`),
  and venue workers. Keep all of these records out of the standalone
  round-robin agent pool and never launch managed sessions inside them.
  `expose_agent: false` denies new managed launches without creating a parent
  claim or erasing retained records: route **only verified child claims** to
  their owning harness worktree session so that owner reconciles and finalizes
  its claimed children bottom-up. Read-only inspection of a child repository's
  worktree list is solely for verifying parent ownership or reporting retained
  roots / genuinely orphaned unowned checkouts whose owner is absent or already
  finalized.
- **Exclude worktrees of other harness repositories.** Behavior overrides
  apply per harness repository, so each harness runs its own fleet monitor.
  Report another harness's worktree only when it visibly blocks a target.
- **Enumerate per project.** Read the harness repository's project registry on
  each host with the native worktree reader. A host or project that was not
  read is a coverage gap, not zero worktrees.

## Path to finalization

For every target whose charter is not indefinite, record its **path to
finalization** in the [fleet register](fleet-register.md): the remaining
acceptance, the next step, its owner, its blocker and the intended ending.
Most worktrees are expected to reach their goal and finalize. There are two
acceptable endings. The worktree's own head agent executes them; the monitor
steers toward them and never finalizes, abandons or edits another owner's
records itself — with one narrow lifecycle exception: verified merged worktrees
with zero open follow-ups that pass all PR/effort disposition, claims, pairs,
history/artifacts, liveness, retention, exact cleanup scope, `git stash list`,
claimed child-worktree, and explicit-hold checks may be finalized and removed
through the native, non-forced operation without a separate operator approval
(unmerged, uncertain, unused, conversation-only, and forced removals still
require explicit operator authorization).

1. **Complete.** The assignment is done and delivered through its required
   gates (review, CI, merge, release or deployment as its delivery bar
   requires). Then the worktree is finalized.
2. **Park.** All outstanding work is checked in and delivered or pushed for
   review. The effort reflects the current status and is tracked by an open
   issue. The worktree releases its claim on the effort. Then the worktree is
   finalized. Choose parking when the work is not needed soon or is blocked
   for a long time. Parking is not a way to avoid an ordinary blocker.

   Parking is conditional on the native finalization gates. Each open PR
   reaches an accepted outcome or a named transfer to a live owner; the effort
   is transferred to a named tracked owner or issue before its claim is
   released; and every outbound resource obligation (child worktrees, venues,
   bridge sessions) is settled. Until those gates pass, the target stays in
   the set with its blocker and next step recorded. The monitor never forces a
   claim release or finalization past these gates.

**Pre-closeout WIP preservation check:** before any closeout, reset, or
finalization (Complete, Park, or operator-authorized counter-course closeout),
verify not only `ahead == 0`, `dirty == 0`, and open PRs, but also inspect
`git stash list` (which is clone-wide, not worktree-local: scope to entries
attributable to the target worktree or its branch, preserve uncertain entries
without modifying them, and leave unrelated owners' entries untouched rather
than requiring an empty shared stack) and any claimed child worktrees
(including each child's branches, working tree, and attributable `git stash list`
entries). A seemingly clean worktree or claimed child with attributable or
uncertain stash WIP must be vision-triaged and preserved for salvage or
operator decision rather than silently discarded on finalize.

An indefinite charter, such as a standing reviewer or a host maintainer, has
no path to finalization. Record it as `indefinite` and judge it by its own
service measures.

Only an indefinite charter is exempt. An **exploratory** target (open-ended,
operator-guided work with no goal set yet) is not indefinite, so the monitor
also records a path for it, but that path belongs to the operator. Its next
step is to establish a goal with the operator or to conclude the exploration,
and its owner is the operator. **The monitor does not interfere with
exploration**: it sends the exploratory agent no steer of any kind, and treats
the operator wait as a required wait (see the light-touch rule in
[agent charters](agent-charters.md#light-touch-for-exploratory-agents)). When
an exploratory target is idle or dormant with no open operator exchange, the
monitor reports it to the operator with a proposed goal, or a recommendation
to conclude and finalize. After the operator sets a goal, classify the new
charter first. A completion charter gets a path that names the acceptance and
the ending as above, and the monitor drives it. A standing charter (for
example an ongoing reviewer or watcher duty) becomes `indefinite` and is
judged by its own service measures, with no finalization pressure.

## Resuming dormant and crashed agents

As resources free up, resume dormant and crashed **agent-session-owned harness
worktrees**. Order them by urgent action, critical-path unblocking, and
oldest-first burn-down so older worktrees are never starved behind a steady
stream of ordinary new campaign work:

1. Active PRs needing immediate author action (`PR NEEDS ACTION`).
2. Critical-path unblockers that other verified harness worktrees wait on
   (ranked by `blocks_count` counting verified harness dependents only).
3. **Age (oldest-first burn-down):** the oldest eligible non-finalized harness
   worktree first (ranked from cached passive inventory honoring explicit
   `started_at` offsets when present, normalizing naive host-local timestamps
   to the originating host's time zone when known, and falling back to per-host
   ordering only for naive timestamps whose origin time zone is unknown;
   re-verified from live ground truth per
   [ground-truth re-verification](round-robin-throughput.md#ground-truth-re-verification-never-trust-stale-ledger-designations)
   rather than trusting stale `required_wait` or `parked-closeout` labels).

Respect host CPU and memory limits. On a saturated host, resume one agent at
a time and verify it is live before the next. Resume the same head session
first, under the charter's head-reactivation or recovery grant (see
[reactivating an inactive head](dormant-correction.md#reactivating-an-inactive-head)
and the [recovery rules](repair-escalation.md#recovery-rules)). Without that
grant, report the candidate and the recommended order. A dormant worktree
whose work is not needed soon is steered to park, not left dormant.

Before reactivating an older or long-dormant worktree, run the
[vision-aligned legacy triage gate](round-robin-throughput.md#vision-aligned-legacy-worktree-triage-pre-reactivation-gate)
against current committed visions and active trajectories so superseded or
counter-course work is never blindly resumed, enforce any charter model and
reasoning-effort requirement at launch time, and rotate clean milestone-bounded
slices through the host's concurrency band per
[round-robin throughput](round-robin-throughput.md#bounded-round-robin-slot-rotation).

## Done state

The fleet duty is **not done unless every target reads FINAL or ACTIVE, or
there are no targets**. `unobserved`, `dormant`, `crashed`, `unknown` and
`waiting` without a named gate all hold the done state open. A live
exploratory target counts as ACTIVE.

The done state is a fleet condition to reach and hold, not an end condition
for a recurring assignment. When every target reads ACTIVE, the duty
continues:

- Keep every agent active. An agent goes idle only when the operator is truly
  needed or a recorded special circumstance applies.
- Under a bounded round-robin grant, keep the configured concurrency band
  (`target_active_min..target_active_max`) productively occupied with active
  unblocked work while cycling clean merged or externally-waiting sessions out
  (`required_wait` or `productive_wait`, via graceful `/exit` for headed CLI
  and explicit retirement for finished headless burst/triage ACP sessions)
  rather than letting idle sessions exhaust host capacity or RAM.
- Answer an agent's basic form prompt when the request is within the charter
  and its [answer scope](pending-input.md). Report other prompts with a
  recommended answer.
- Continue to steer every target along its path to finalization.
