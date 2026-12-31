# Fleet monitor charter

Back to [Monitor agent fleet](../SKILL.md).

Copy this template into the existing canonical effort, supervisory record or
current-owner checkpoint. Leave a field `unknown` rather than inventing it.
A filled charter records authority; it never creates authority that the
original operator source did not grant.

```text
Original operator source: <exact reference and necessary wording>
Charter owner: <session/worktree that owns this role; transfer requires acceptance>
Report home: <private destination for findings>

Scope
  Targets: <for a recurring fleet charter: every worktree of this harness
    repository with an assigned agent that is not finalized, including
    dormant and crashed ones, on any machine; see
    references/path-to-finalization.md "Target set". Otherwise: named
    workspaces/owners resolved through topology readers>
  Harness repository: <the one repository whose worktrees this monitor
    tracks; other harnesses run their own monitor>
  Roster source: <fixed list | re-resolved each cycle from the topology
    manifest and transport readiness: add ready, retire removed, keep
    unready as a gap. Machines only find targets; a target on an unreached
    or held machine stays a target, recorded as unobserved>
  Exclusions: <named owners or worktrees never observed or steered;
    worktrees created in service of another worktree and other harness
    repositories are excluded by default>
  Model requirement: <selected model and reasoning effort targets must run, or
    none; enforce at launch time with explicit CLI override flags on resumed
    sessions, queue non-disruptive live switches for running legacy sessions,
    and verify from runtime context/usage metadata rather than per-turn notices;
    see references/round-robin-throughput.md>
  Observation period: <time range or "from now">

Mode: read-only sweep | recurring observation | steering | dormant correction
  | repair (modes combine only when each has its own grant)
  Enforced goals: <G1-G4 and G6 for a finite sweep | G1-G6 for a recorded
    recurring assignment; see SKILL.md "Enforced goals">
  Drive posture: <conservative (default) | relentless, only by explicit
    operator grant; see references/watchdog-checks.md "Drive posture". The
    posture changes what counts as waste, never the authority of any scope>
  Hold policy (relentless only): <a hold is kept only with a recorded
    specific reason: clear resource contention, or lifting it would worsen
    a known issue or outage. Every other hold is reported for review and
    lifted only by the operator's direction; record who lifted which hold,
    when, and the source>
  Cadence and wake source: <existing scheduler/event; required for recurring>
  Confidence cadence: <tight cadence used until confident, e.g. 15 minutes;
    recurring only>
  G5a/G5b split: <enabled | strict all-venue (default); when enabled, G5a
    observed health across reachable in-scope targets drives cadence relaxation
    while G5b tracks known coverage gaps and operator-paused venues on a slower
    backoff; see references/hub-and-spoke-ledger.md>
  Paused venues: <explicitly operator-paused hosts tracked as G5b debt, or none>
  Healthy sweeps to relax: <consecutive healthy sweeps before leaving the
    confidence cadence, default 2. Any waste finding returns to the confidence
    cadence. Under strict all-venue accounting (default), a sweep is healthy
    only when every target was read and classified with no waste disposition.
    A coverage gap or unknown target earns no healthy-sweep credit
    (unreadable state is never healthy) unless the charter explicitly excludes
    that venue; the unknown-state limit governs reporting, not health. When
    G5a/G5b split is enabled, G5a health is evaluated over all reachable,
    in-scope targets (zero waste) while known gaps and paused venues stay
    visible as G5b coverage debt without blocking G5a cadence relaxation>
  Coordinator topology: <standalone monitor | hub-and-spoke front-door (delegates
    delta collection, target analysis, topology planning and self-improvement to
    ephemeral sub-agents; never absorbs direct coding or finite campaign execution)>
  Structured ledger: <path/command for persistent per-worktree ledger
    (worktrees, grants_holds, threads, steers, sweeps, charter) so checkpoint.md
    stays < 2 KB; or flat supervisory notes>
  Tick digest: <start every recurring ledger-backed tick with
    fleet_steward_ledger.py tick digest (< 2 KB above-the-fold Attention +
    cross-timezone/same-second deltas + below-the-fold SQL counts + targeted/
    bulk drill-down handles; --full for on-demand audits); delegate deep target
    analysis to bounded cheaper sub-agents so steady-state ticks stay minimal>
  Context rollover ceiling: <configurable prompt-usage ceiling, e.g. ~60%,
    triggering proactive native context rollover with a < 2 KB checkpoint.md
    before context pressure degrades steady-state ticks>
  Active and parked cadences: <e.g. 30 minutes active, 2 hours parked>
  Adaptive cadence: <granted | not granted; when granted, switch by fleet
    health by replacing the single owned schedule, never running two>
  Early-check triggers: <question at half its revisit time, two observations
    without delta, validation over budget, unanswered change request past its
    limit, recorded deadline passed>
  End condition: <finite stop criterion or explicit indefinite service + owner;
    an open-ended assignment is never self-declared done>
  Done state: <recurring fleet charter: every target reads FINAL or ACTIVE
    (or, under a bounded round-robin grant, the configured concurrency band
    stays productively occupied with active unblocked work while clean merged
    or externally-waiting sessions cycle out as required_wait/productive_wait
    rather than exhausting host capacity or RAM), or none remain; held, not
    ended: keep active slots productive and answer in-charter form prompts.
    See references/path-to-finalization.md>
  Path to finalization: <recorded for every non-indefinite target in the
    fleet register: remaining acceptance, next step, owner, blocker,
    ending complete or park; park only after open PRs, effort transfer to a
    named owner and resource obligations are settled; an exploratory target's
    path is owned by the operator (next step: set a goal with the operator,
    or conclude) and its agent gets no steer; executed by the target's own
    head agent (except verified merged worktrees with zero open follow-ups
    passing all PR/effort disposition, claims, pairs, history/artifacts,
    liveness, retention, exact cleanup scope, and explicit-hold checks, which
    may be finalized and removed through the native, non-forced operation
    without a separate operator approval)>
  Dormant resume order: <urgent PR action (PR NEEDS ACTION across the full
    eligible pool), then critical-path work verified harness dependents wait
    on, then age (oldest-first burn-down) by default per
    references/path-to-finalization.md; record any intentional override
    explicitly; host CPU/memory limits; under the recovery or
    head-reactivation grant>
  Round-robin throughput: <disabled (default) | granted concurrency band
    (target_active_min..target_active_max, max_slots) run as a continuous
    automatic recurring-cycle step on every tick: separate standing specialists
    from rotating milestone-bounded slices, check vacated/below-cap host slots,
    process verified-clean parked-closeout candidates (verified merged
    worktrees with zero open follow-ups may be finalized and removed through
    the native, non-forced operation without a separate operator approval once
    all PR/effort disposition, claims, pairs, history/artifacts, liveness,
    retention, exact cleanup scope, and explicit-hold checks pass; unmerged,
    uncertain, unused, conversation-only, and forced removals still require
    explicit operator authorization),
    cycle clean idle merged/waiting headed sessions out via graceful /exit and
    explicitly retire finished burst/triage headless ACP sessions while
    retaining required_wait/productive_wait ledger records, and rotate the next
    vision-triaged dormant or re-steered worktree in on the charter's required
    model and reasoning effort; see references/round-robin-throughput.md>
  Vision-alignment triage gate: <pre-reactivation audit of dormant worktrees
    against current visions persisted in worktrees.triage_status (unreviewed |
    aligned | parked-resteer | parked-superseded | parked-closeout) while
    preserving lifecycle disposition; counter-course salvage/reset/abandon,
    forced cleanup, and unmerged/uncertain/unused/conversation-only disposal
    require separate explicit operator authorization (distinct from native,
    non-forced finalization and removal of verified merged worktrees with zero
    open follow-ups)>

Steering scope (only if explicitly granted; else "none")
  Recipients: <owners/selectors allowed to receive steers>
  Permitted purposes: <e.g. return to parent, smaller discriminating
    experiment, next acceptance criterion, verify and finalize, rework own
    charter/plan, backfill own charter>
  Excluded purposes: <e.g. scope change, merge, deploy, stop/start, approvals>
  Validity: <expiry, revision or revocation condition>
  Limits: <one outstanding steer per target+issue; other caps>

Answer scope (only if explicitly granted; else "none")
  Recipients: <owners/selectors whose parked questions may be answered>
  Permitted question classes: <routine decisions within the worker's own
    delegated authority, e.g. ordering, retry/validation depth, continue;
    optionally "goal-advancing option" under relentless posture only, see
    references/pending-input.md>
  Excluded: <permission/approval prompts, destructive, access/spend,
    objective change, deployment, raising caps or review-round limits>
  Validity: <expiry, revision or revocation condition>

Dormant correction scope (only if explicitly granted; else "none")
  Record kinds: <effort plan, workspace title/summary, agenda cursor,
    pending handoff baton (only via a verified record-only supersede)>
  Candidates: <inactive owners active in the observation period; finalized
    workspaces with open efforts included or not>
  Apply mode: <clear corrections direct, ambiguous batched | recommend only>
  Excluded effects: <messages, checkout/branch/claim writes, finalize,
    abandon, reset, approvals, deployment>
  Record publication: <monitor's own writable workspace and review gate>
  Validity: <expiry, revision or revocation condition>

Repair scope (only if explicitly granted; else "none"; see
    references/repair-escalation.md)
  Recipients: <owners/selectors whose blockers may be repaired>
  Rung ceiling: <R1 diagnose | R2 doctor records | R3 recover transport or
    session | R4 named disruptive effects, including a seeded successor in
    the same worktree under a granted class, through native succession
    that preserves predecessor lineage and is verified as the
    authoritative native head>
  Head reactivation: <none (default) | resume inactive heads of named
    targets at R3; see references/dormant-correction.md "Reactivating an
    inactive head">
  Host-shared services: <"none" when the host has an assigned maintainer;
    otherwise services that may be restarted, or "none">
  Direct access: <declared SSH profiles/transports usable for diagnosis>
  Delegation: <parallel sub-agent delegates allowed; concurrency bound; one
    per target or shared service>
  Excluded effects: <e.g. credential changes, successors outside a granted
    R4 class, new worktrees, lock or baton removal, owner-store hand edits;
    runtime updates and reinstalls always route to the fleet maintainer>
  Validity: <expiry, revision or revocation condition>

Keep-alive and lifecycle (see SKILL.md section 7)
  Assignment map source: <dispatcher's intended-state map, or "none">
  Fleet register location: <monitor-owned record; see
    references/fleet-register.md>
  Planned-lifecycle scope: <none | stop, update, restart or periodic cycling
    of named persistent agents at a safe checkpoint; requesters accepted>
  Maintenance-window handling: <hosts and maintainers whose requests this
    monitor quiesces and restores; "none" when not assigned. If the monitor
    or maintainer runs on such a host, name the off-host coordinator or
    native handoff that holds window state and restores agents>
  Standing recovery grants: <agent-dispatch retained-pairing grants this
    monitor keeps, revokes or holds until host-ready; see the agent-dispatch
    standing-charters guide>
  Duty transfers: <dispatcher reference; Close confirmation owner>
  Validity: <expiry, revision or revocation condition>

Agent charter maintenance (see references/agent-charters.md)
  Summary home: <monitor-owned private directory, one summary per target>
  Operator-goal register: <location in the supervisory record of verbatim
    operator-defined root goals, each with its source reference>
  Goal establishment: <standing (role-inherent default) | excluded by
    <reference>; goal nudges and charter-lodging steers need no separate
    steering grant, still follow references/steering.md, and are reported
    rather than sent in a finite read-only sweep>
  Backfill: <goal-establishment steer (default) | recommend only | dormant
    backfill>
  Light-touch rule: <operator-guided exploratory agents get no steer of any
    kind; goals are set with the operator first (proposed to the operator,
    never to the agent); drive the agent only after it has a goal>
  Churn report: <per recurring sweep: finalized, allocated, aging targets>

Watchdog thresholds (see references/watchdog-checks.md)
  Question revisit time and required default: <e.g. 30 minutes; every
    question carries a recommended default>
  Prerequisite depth limit: <e.g. one level without a named failed boundary>
  Validation proportionality budget: <e.g. minutes per small, low-risk change>
  Open-obligation limits: <unanswered change request, approved without
    consent, unconsumed handoff>
  Delivery bar: <merged | released | deployed and live-verified, per root>
  Escalation: <one report to owner when a delivered steer stalls past its
    revisit time or a second steer goes unheeded>
  Unknown-state limit: <consecutive unknown observations before one report>

Self-improvement (see references/self-improvement.md)
  Weak-point catalogue: <consuming repository's own filled-in catalogue,
    created from assets/WEAK-POINTS.md; unknown until one exists>
  Adapter and readers: <consuming repository's adapter skill / reader table>
  Source-change and publication authority: <none | scope, destination and
    rolling-change policy for folding learnings>
  Upstream route: <owner of this generic skill; anonymized issue or change>

Holds and later narrowing: <references, newest first>
Thread register: <monitor-owned notes file referenced from the checkpoint;
  see references/thread-register.md. Seeded with the main and
  self-improvement threads>
Acceptance: <what a completed sweep or a healthy service period must show>
```

## Acceptance checks

- The report shows evidence for every applicable enforced goal (G1-G4 and
  G6, plus G5 under a recorded recurring assignment); a missing goal marks the
  sweep incomplete, and an open-ended assignment was never self-declared done.
- Every waste finding and steer maps to a weak-point pattern or "no new
  pattern", and monitor difficulties were captured as proposed improvements.
- Every target resolves through an existing owner, or is a recorded gap.
- Under a recurring fleet charter, the target set is every non-finalized
  worktree of the harness repository with an assigned agent, independent of
  machine reach: each unreached one is listed as `unobserved` with a reason,
  each non-indefinite target has a path to finalization (complete or park),
  and the duty is reported done only while every target reads FINAL or
  ACTIVE, or none remain.
- A recurring cycle with a re-resolved roster records its manifest source,
  readiness results and machines added, retired or kept as gaps.
- Every finding cites evidence and a coverage manifest; inferred purpose is
  marked with confidence.
- **Messages sent** is `none` in a finite read-only sweep. Otherwise every
  steer is either a goal-establishment steer under the standing authority or
  within the steering scope, and each has a persisted pending record before
  send and a recorded result after.
- Every parked question was reported or classified; each answer was within
  the answer scope, persisted before sending and rechecked as still pending.
- Each dormant correction had a liveness recheck and revision re-read
  immediately before the write and an owner readback after; live-idle, newly
  active and unknown targets were left unchanged.
- Each repair stayed within the repair scope's recipients and rung ceiling,
  climbed one rung at a time with evidence captured first and a readback
  after, and each parallel delegate held one target or shared service and
  never messaged or steered a worker.
- Every target has a current charter summary with its kind; exploratory
  targets received no completion pressure, and every completion target shows
  its remaining acceptance and the resolution step due.
- Every set-to-work target shows an outcome-shaped root goal with its source
  (operator-defined verbatim, agent-stated or a confidence-marked draft),
  the alignment of its recent work and its projected progress. A missing or
  activity-shaped root has a goal-establishment steer or a recorded reason
  not to send one, and no operator-defined goal was paraphrased.
- Holds, review bars, approvals, resource limits and ownership are unchanged
  by the monitor.
- The drive posture is recorded. Under relentless posture, every kept hold
  shows its recorded specific reason, every other hold was reported for
  review, and every lifted hold records who lifted it, when and the source.
- Every goal-advancing answer was within a granted answer scope, followed an
  immediate re-capture of the same form and cursor, picked no excluded
  option, and has a pending record before and a result after.
- Every blocker names an owner who diagnoses the root cause and drives the
  fix, or is reported as unowned.
- The monitor asked no blocking question; every wait it reports is classified
  required, productive or waste with evidence.
- Each escalation was reported once with evidence, a recommended decision and
  its default, after the steer ladder or for a decision only the operator owns.
- Every operator message was classified in the thread register; each reply
  named the threads that moved, side-quests were delegated with a recorded
  owner, and no thread closed without its exit criterion.
- When bounded round-robin throughput is granted, every recurring tick checked
  vacated/below-cap host slots, cycled clean idle merged/waiting headed
  sessions out via graceful `/exit` (retaining `required_wait`/`productive_wait`
  records) and retired finished burst/triage ACP sessions, verified
  `git stash list` and claimed child worktrees before any closeout/finalization,
  and enforced the charter's context rollover ceiling with a `< 2 KB`
  `checkpoint.md`.
- Static documentation tests do not qualify runtime behavior, delivery or
  rollout of this role.
