# Per-agent charters and driving to resolution

Back to [Monitor agent fleet](../SKILL.md).

The monitor exists to keep already-assigned agents on task and to drive their
work to resolution. A healthy fleet churns: agents finish their charters,
finalize and drop out, and new agents are allocated for new work. Over time, a
monitor that is doing its job has fewer long-lived targets, not more.

## Drive by outcome goals, not activity

The monitor drives each agent toward its **root goal**: the observable end
state that is true when the work is done, or, for a standing service, the
steady state it maintains. A root goal is not a description of what the agent
is doing now. Its current slice, PR, experiment or review round is evidence of
progress toward the goal, never the goal itself.

| Activity-shaped (a defect) | Outcome-shaped (a root goal) |
|----------------------------|------------------------------|
| "Fixing type errors in the CLI module" | "Every Python module in the repository passes strict type checking, enforced first for new code and then for all existing code" |
| "Debugging the container SSH login" | "A container definition that can be instantiated on a supported host, reached over SSH or the messaging transport, and run the harness like any other machine" |
| "Watching the review queue" | "Every incoming PR in scope receives a review within the agreed latency" (standing) |

A good root goal names who or what reaches which state, the acceptance
evidence that proves it, and any ordering the operator required. Judge every
set-to-work target against it each sweep (exploratory targets keep the light
touch below):

- **Alignment.** Does the recent work clearly advance the root goal, or is it
  a detour, a self-added prerequisite or an unrelated tangent?
- **Projected progress.** Given the remaining acceptance and the recent rate
  of real deltas, is the goal converging, stalled or receding?
- **Delivery evidence.** Judge closeness against the target's own recorded
  delivery bar, preserving its original acceptance gate. When that bar
  requires a live outcome, require live evidence: the outcome exercised
  through its ordinary path (deployed, installed, an ordinary task actually
  completing); merged source changes, healthy readiness probes and checked
  plan boxes do not meet it. Report such work as source-only progress, with
  the validation items still unproven, and steer the target to name its next
  live-verification step. A `merged` or `released` bar is met by merged or
  released source.

A missing root goal, or a "root" that only restates the current activity, is
itself a finding. The fix is a **goal-establishment steer** (below), not a
monitor-side rewrite.

### Goal precedence

1. **Operator-defined goal.** A goal the operator stated for the target is
   recorded verbatim with its source in the monitor's operator-goal register
   (in the supervisory record) and wins over every other source. The monitor
   never paraphrases, narrows or enlarges it.
2. **Agent-stated goal.** The goal the agent has lodged in its own charter,
   derived from its original operator source.
3. **Monitor draft.** A goal the monitor infers from the original source and
   history, always marked with confidence. A draft is a proposal for the agent
   to adopt or correct; it is never operator authority and never widens what
   the agent may do.

When an agent-stated goal conflicts with an operator-defined goal, steer the
agent to adopt the operator's wording. When two operator sources conflict,
preserve both and report once to the operator with a recommended reading.

## Standing goal-establishment authority

The fleet-monitor role, and any **equivalent supervisory agent** (one holding
a recorded charter from the same operator to supervise the target, such as
another fleet monitor or a dispatcher that adopts this contract), **holds
standing authority to send goal-establishment steers**. It needs no separate
steering grant for them. The authority covers exactly two purposes:

Neither purpose applies to an exploratory target; its goal is set with the
operator first (see the light-touch rule below).

- **Goal nudge.** Ask an agent that has been set to work without an
  outcome-shaped root goal to establish one from its original operator
  source. Include the monitor's draft, marked with confidence.
- **Charter lodging.** Ask an agent to lodge its root goal, its acceptance
  evidence and its finalization criterion in its own charter (its canonical
  effort Goal, checkpoint or workspace record), and to re-derive its plan and
  next action from that goal. When an operator-defined goal exists, relay it
  verbatim with its source reference and ask the agent to lodge it unchanged.

The authority is standing, not unbounded:

- It applies only to a recorded recurring observation or steering assignment,
  unless the charter or a later operator instruction excludes it. A finite
  one-shot read-only sweep, dormant correction and repair modes send no goal
  steers unless a steering grant already covers them; each reports the goal
  steers it would send and keeps **messages sent: none**.
- Every goal steer still follows the [steering protocol](steering.md): current
  head, recheck holds and exclusions, deduplicate (one outstanding goal steer
  per target), persist before sending and the peer-engagement rules. An
  all-work hold or a recorded exclusion still means no message.
- It never changes an operator-defined root, approves a scope change, sets a
  goal the original source cannot support, or adds effect authority (deploy,
  merge, spend, access, approvals). An agent that adopts a goal still needs
  its own grants for every effect.
- The agent writes its own record. The monitor reconciles the adopted wording
  into its summary and never edits a live agent's charter.
- When the agent reports that its source cannot support any outcome goal, or
  disputes the draft, record the dispute and report once to the operator with
  the draft and a recommended decision. Do not send a second goal steer on the
  same evidence.

Other corrective steers (next criterion, finish line, plan rework, detour
correction) still need the charter's steering scope.

## Keep a summarized charter for every target

For every observed target, keep one private summary in the monitor's own
state (for example in native session state via `session_artifacts` under
`notes/agents/<workspace-id>/charter.md` or the session's private `files/`
folder when its retention and sharing policy permits it, or otherwise in
approved local storage outside any checkout — private working state, never
inside a repository or knowledge worktree), referenced from the supervisory
record, filled in from [the agent charter template](../assets/AGENT-CHARTER.md).
Key it by stable workspace identity, not session or title. Update it when a
sweep observes a material delta: a new operator source, a changed acceptance criterion, a completed slice or a
changed blocker. Keep it short, because it is the index the monitor reads
first every cycle, before deeper history.

**The agent's own charter is authoritative; the monitor's copy is a summary.**
The agent's charter lives where the agent keeps it: its canonical effort,
checkpoint or workspace record. When the two diverge, record the divergence
and the source of each side. Then steer the agent to reconcile its own
charter, or correct an inactive owner's record under
[dormant correction](dormant-correction.md). Never overwrite a live agent's
record to match the monitor's inference.

### Workspace record hygiene

Every set-to-work workspace should be legible from the roster alone:

- **Title names the outcome.** A blank title, or a title that does not
  express the workspace's outcome or role (for example, an implementation
  detail copied from a commit subject, or an instruction echoed from the
  launch prompt), is a finding. Judge the wording, not its source: a commit
  subject or launch prompt that already names the outcome is compliant. Ask a
  live owner to set an outcome-shaped title and a summary naming its charter,
  next acceptance item and blocker, under the standing goal-establishment
  authority below. For an inactive owner, recommend the correction or apply it
  under dormant correction.
- **Origin matches its creator.** A workspace an operator or interactive
  session created must not be tracked as automation-owned, and the reverse.
  Correct a mis-track only through the owning tool's supported setter; when
  none exists, record the missing setter as a weak point. Never hand-edit the
  owner's registry.
- **Automation workspaces retire.** Automation-owned workspaces that
  accumulate without activity are a retirement defect in the producing
  worker. Report it to that worker's owner; the monitor does not clean it up.

Inventory covers every declared host and every registered project, not only
hosts with live sessions. A user-created workspace that has an assigned agent
but no live head is still a target, per the
[target set](path-to-finalization.md#target-set): it has a driving owner, a
recorded park, or a close-out recommendation. A workspace that has never had
an assigned agent is inventory only: list it in the coverage manifest, but it
needs no disposition and does not count toward fleet completion.

### Encourage each agent to keep its own charter

An agent that has been set to work but has no discoverable charter (an
outcome-shaped root goal, acceptance, kind and finalization criterion) is a
weak point: its successor, its operator and the monitor all have to
reconstruct its goal from history. Send one bounded **charter backfill** steer
under the standing goal-establishment authority above. It carries the
operator-defined goal verbatim when one exists, otherwise the monitor's draft
summary marked with confidence, and asks the agent to adopt or correct it in
its own record. Under dormant correction scope, backfill an inactive owner's
record directly, using that mode's clear-versus-ambiguous rules. When the
charter excludes goal steers, recommend the backfill. Reconcile the agent's
adopted wording into the monitor's copy, not the reverse.

## Classify each target's charter kind

| Kind | Meaning | What the monitor drives |
|------|---------|-------------------------|
| **Completion** | A finite outcome with acceptance criteria | Progress to the next acceptance criterion, then verification and finalization through the agent's own flow |
| **Standing** | An explicitly indefinite service, such as a reviewer or watcher | Staying on course: intake coverage, latency and loop discipline. Never push it toward finalization |
| **Exploratory** | No goal set yet: design discussion, questions and answers, or a back-and-forth with the operator | Light touch only (below) |

Record the kind, the evidence and a confidence. Charter text, an effort's
plan, an operator's assignment message or a claimed task establishes the kind.
A worktree title or a guess does not.

### Light touch for exploratory agents

Open-ended, operator-guided exploration belongs to the operator. **Do not
interfere with it.** Do not force an agent to move when it is engaged in
design discussion or a back-and-forth with the operator. For an exploratory
target:

- Send it no steer of any kind: no idle, goal, completion, park or
  charter-rework nudge. Goal-establishment authority does not apply to it.
- Waiting on the operator is a required wait, not waste.
- Record observations only, in the monitor's own records.
- When uncertain whether a goal was set, treat the agent as exploratory and
  note the uncertainty.
- **Set goals with the operator first.** When an exploratory target has gone
  idle with no goal and no open operator exchange, report it to the operator
  with a proposed goal (or a recommendation to conclude and finalize). The
  operator decides. Only after the operator sets a goal, or tells the agent to
  conclude, does the agent become a target the monitor drives, classified as
  completion or standing like any other set-to-work agent.

An agent becomes a completion or standing target once it is **set to work
with a goal**. Signals include an operator assignment with a goal or go-ahead
(for example "implement", "go", or acceptance criteria), a created effort,
plan or claimed task, or autonomous execution against a stated objective.
From that point, the monitor stays on its case.

## Drive completion charters to resolution

Each sweep, for each completion target, record the remaining acceptance
criteria, the last delta, and the time since the agent was set to work. Then
pick the smallest steer that moves it toward resolution:

1. **Next criterion.** When the agent is between slices, name the next unmet
   acceptance criterion and the one action that advances it.
2. **Finish line.** When the criteria appear met but the agent has not
   finalized, ask it to verify the criteria against current evidence and
   finalize through its own finalization flow. The monitor never finalizes,
   abandons or retires a worker itself — with one narrow lifecycle exception:
   verified merged worktrees with zero open follow-ups that pass all PR/effort
   disposition, claims, pairs, history/artifacts, liveness, retention, exact
   cleanup scope, `git stash list`, claimed child-worktree, and explicit-hold
   checks may be finalized and removed through the native, non-forced operation
   without a separate operator approval (unmerged, uncertain, unused,
   conversation-only, and forced removals still require explicit operator
   authorization).
3. **Rework the charter or plan.** When the plan has drifted, the charter has
   grown beyond its original source, or acceptance is stale, ask the agent to
   rework its own charter and internal plan. It should restate the acceptance
   from the original source, move nonblocking discoveries to the appropriate
   backlog, and set an explicit return. Changing the root objective still
   requires its operator.
4. **Blocked on infrastructure.** Hand the target to
   [graduated repair](repair-escalation.md) under its grant, or report it.

A standing target gets only the on-course check: is it covering its intake,
honoring its loop rules and recording its results? Never steer it toward
completion.

Never push a premature finalization, lower an acceptance bar, or count a
merged child as the root's completion, just to reduce the roster.

### Under relentless drive posture

When the charter's drive posture is `relentless` (see
[watchdog checks](watchdog-checks.md#drive-posture)), the monitor treats these
as waste for a set-to-work target: the agent idles with an open root and no
required wait; a hold has no recorded specific reason; a blocker has no
assigned owner who diagnoses its root cause and drives the fix; or a
goal-advancing question stays unanswered. Record each hold in the target's
summary with who set it, its reason and, when lifted, who lifted it and when.
The posture never widens authority: exploratory targets still get a light
touch, standing targets still get no completion push, required waits stay
required, and operator-set holds are lifted only by the operator's direction.

## Report churn

Each recurring sweep reports the fleet's churn: completions and finalizations
observed, new targets allocated, and each completion target's age since it
was set to work against its last delta. A long-lived completion target with
no recent delta is the first candidate for a resolution steer or repair. A
shrinking or steadily churning roster is evidence that the monitor is working.
A growing roster of aging targets is a weak point to report.
