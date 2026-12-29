# Hub-and-spoke front-door coordinator and structured ledger

Back to [Monitor agent fleet](../SKILL.md).

This reference defines the optional **hub-and-spoke front-door** operating
model, **revision-gated lazy loading**, **G5a/G5b health accounting**, and the
**structured per-worktree ledger contract** for sustained fleet supervision.
It keeps role playbooks distinct while letting an operator converse with one
standing front-door coordinator without collapsing guidance or overflowing
context windows.

## Hub-and-spoke front-door topology

`monitor-agent-fleet`, `managing-agent-topology`, and
`maintain-agent-infrastructure` remain separate, composable playbooks with
single-owner effects. An operator may charter one standing **front-door
coordinator** that holds the conversational interface (status queries, new
requests, operator decision packets, and grant/hold capture) and delegates
heavy analysis, planning, and maintenance through bounded ephemeral sub-agents
or separate standing specialists:

| Delegate / specialist | Loaded scope | What it returns |
|---|---|---|
| **Delta Sweep Collector** (ephemeral sub-agent) | Read-only host/project roster and result snapshots | Changes only: newly idle heads, new `input_required`, PR/merge transitions, overdue steers/revisits, and coverage deltas |
| **Target Analyst / Ramp-Up** (ephemeral sub-agent) | One changed, idle, or blocked workspace's history, effort, and PRs | Compact structured row update (`disposition`, `root_goal`, `blocker`, `last_rampup_cursor`, `brief`) plus standalone decision-packet fields |
| **Topology / Dispatch Planner** (ephemeral sub-agent) | `managing-agent-topology` playbook on demand when work arrives or a slot frees | Capacity/admission check, placement proposal, and complete bootstrap charter for a dedicated worker workspace |
| **Hygiene / Self-Improvement Worker** (ephemeral sub-agent) | Off-tick `self-improvement.md` fold and read-only claim-sweep planning | One rolling guidance change and conservative claim-sweep plan |
| **Standing specialists** (separate worktrees) | Host infrastructure maintainer; independent PR reviewer | Independent execution behind the front door to preserve blast-radius and review-independence boundaries |

**Hard boundary:** the front-door coordinator never absorbs direct coding or
finite multi-PR campaign execution onto its own worktree. Finite tasks and
multi-PR campaigns are dispatched to dedicated worker worktrees on arrival,
preserving the coordinator's light conversational context.

## Revision-gated lazy loading and delta-only sweeps

Re-reading every full reference file on every sweep burns context without
adding signal. At the start of each recurring cycle:

1. **Check committed source revisions** (for example via `git rev-parse` /
   diff on committed role and adapter paths) to confirm whether the skill or
   consumer adapter changed since the last cycle; re-read the skill or adapter
   in full only on initial assignment, when missing from context, or when its
   committed revision changed.
2. **Lazy-load specialized references** (`repair-escalation.md`,
   `dormant-correction.md`, `path-to-finalization.md`, `pending-input.md`)
   only when that trigger fires or its committed revision changed.
3. **Run `tick digest` on ledger-backed cycles**
   (`python <skill-base>/scripts/fleet_steward_ledger.py tick digest`) to get a
   compact above-the-fold view of active alerts, changes since the last sweep,
   and below-the-fold discovery counts + targeted/bulk drill-down handles
   without dumping full tables into coordinator context. Delegate deeper
   inspection of flagged deltas to a bounded sub-agent, and run
   `tick digest --full` when assembling a complete on-demand audit.
4. **Evaluate watchdog triggers before taking the delta-only fast path.** The
   ledger digest complements — never replaces — independent live host/roster
   observation and time- or repetition-based checks in
   [watchdog checks](watchdog-checks.md) (two consecutive observations without
   progress, an elapsed validation or open-obligation deadline, or an overdue
   question revisit time). Check those independent roster and watchdog triggers
   (and any due round-robin rotation pass below) before skipping deeper
   inspection; only when the Delta Sweep Collector reports zero state
   transitions, zero new `input_required` prompts, zero overdue steers or
   threads, zero elapsed watchdog triggers, **and** no round-robin slot
   rotation or closeout action is due, record one compact sweep observation row
   and finish the tick in one turn without spawning analyst sub-agents.
5. **Execute the continuous round-robin rotation pass (when granted).** Under a
   recorded round-robin / planned-lifecycle grant, check vacated or below-cap
   host slots on every recurring tick: process verified-clean `parked-closeout`
   candidates (verified merged worktrees with zero open follow-ups may be
   finalized and removed through the native, non-forced operation without a
   separate operator approval after verifying PR/effort disposition, claims,
   pairs, history/artifacts, liveness, retention, exact cleanup scope,
   `git stash list`, claimed child worktrees, and explicit holds; unmerged,
   uncertain, unused, conversation-only, and forced removals still require
   explicit operator authorization), cycle clean idle merged or externally-waiting
   headed sessions out via graceful `/exit` (retaining `required_wait` or
   `productive_wait` ledger records) and explicitly retire finished headless
   burst/triage ACP sessions, and rotate the next qualified dormant or
   re-steered worktree in on the charter's required model and reasoning effort
   after passing the mandatory vision-alignment triage gate (see
   [round-robin throughput](round-robin-throughput.md)).

## G5a (Observed Health) vs G5b (Coverage Debt)

Requiring 100 percent gap-free coverage across every declared host before
earning any healthy-sweep credit causes a single offline roaming machine or an
unavailable reader to pin adaptive cadence at zero forever. A recurring charter
may enable the **G5a/G5b split**:

- **G5a — Observed Health:** tracks consecutive waste-free sweeps across all
  reachable, in-scope targets. Once G5a reaches the charter's required streak
  (default two), adaptive cadence may relax from confidence to active or parked.
  Any waste finding on a reachable target resets G5a to `0` and returns to the
  confidence cadence.
- **G5b — Coverage Debt:** tracks unreachable hosts, unavailable readers, and
  explicitly operator-paused venues separately on a slower retry/re-check
  backoff. Coverage debt stays visible in every sweep report and never counts
  as empty or healthy, but known G5b debt does not permanently block G5a
  cadence relaxation.

Charters that require strict all-venue completeness before relaxing cadence
leave `G5a/G5b split: strict all-venue`, preserving the default rule that any
coverage gap earns no healthy-sweep credit.

## Structured per-worktree ledger contract

Maintaining five flat Markdown files (`CHARTER.md`, `fleet-register.md`,
`thread-register.md`, per-target `charter.md`, and an operator-goal register)
forces O(N) re-reading on every query and causes silent middle-truncation at
artifact read limits. A sustained coordinator should instead store operational
state in a queryable structured ledger (such as a local SQLite database
persisted outside any single session window) keyed by `worktree_id`:

| Table | Key columns | Purpose |
|---|---|---|
| `worktrees` | `worktree_id`, `host`, `charter_kind`, `root_goal`, `root_source`, `effort_ref`, `delivery_bar`, `disposition`, `triage_status`, `wait_class`, `blocker`, `active_prs_json`, `last_delta_at`, `last_rampup_cursor`, `brief` | O(1) per-worktree status lookup, pre-reactivation vision-triage gating, sub-agent partial updates, and standalone decision packets |
| `worktree_dependencies` | `id`, `worktree_id`, `dep_kind`, `dep_ref`, `description`, `status`, `created_at`, `resolved_at`, `resolution_note` | Directed dependency graph (`worktree`, `pr`, `time`, `promotion`, `operator`, `external`) solved every tick to auto-unblock waits and prioritize critical-path blockers |
| `grants_holds` | `id`, `target_or_class`, `kind`, `verbatim_text`, `origin_ref`, `created_at`, `status`, `superseded_by` | Verbatim authority and hold lineage without silent overwrites |
| `threads` | `id`, `kind`, `origin`, `owner`, `status`, `next_check`, `exit_criterion` | Durable thread register walked at cycle start |
| `steers` | `id`, `worktree_id`, `issue_key`, `msg_id`, `sent_at`, `delivery_stage`, `adopted_at`, `status` | Deduplicated outbound steer tracking (at most one open steer per target + issue) |
| `sweeps` | `id`, `at`, `host_coverage_json`, `deltas_json`, `healthy_streak`, `coverage_gaps_count`, `waste_count`, `cadence` | G5a observed-health streak, G5b coverage debt, and delta history |
| `charter` | `owner_worktree_id`, `mode`, `posture`, `wake_handle`, `cadences`, `charter_json`, `revision` | Consolidated canonical coordinator charter |

**Shipped CLI (`scripts/fleet_steward_ledger.py`):** this skill ships a
portable, zero-dependency Python SQLite CLI (`scripts/fleet_steward_ledger.py`,
backed by `scripts/fleet_steward_schema.py`, `scripts/fleet_steward_store.py`,
`scripts/fleet_steward_deps.py`, `scripts/fleet_steward_sync.py`,
`scripts/fleet_steward_tick.py`, and `scripts/fleet_steward_reports.py`)
storing state at `$FLEET_STEWARD_LEDGER_DB` (default
`~/.fleet-steward/ledger.sqlite3`):

- Invoke directly with Python (`python <skill-base>/scripts/fleet_steward_ledger.py ...`)
  rather than through a Windows `.cmd` wrapper shim so JSON arguments are never
  quote-stripped. Every JSON flag (`--active-prs`, `--host-coverage`,
  `--deltas`, `--charter-json`) also accepts `@<file>` or `-` (stdin).
- `sync --bridge-fleet <path|-> --worktrees-fleet <path|->` reconciles live
  central fleet status cache snapshots (`agent-bridge list --fleet --json`,
  `GET /api/v1/fleet-snapshot`, `agent-worktrees --project <repo> fleet --json`,
  `list --passive --json`) into `worktrees` — inserting newly discovered
  worktrees, fixing stale `running`/`dormant`/`finalized` dispositions, merging
  open PR state, recording `last_fleet_sync_at`, and automatically solving the
  dependency graph.
- `worktree cycle-out <id> [--dep <kind>:<ref> ...]` records a clean non-FINAL
  exit: without `--dep` (and no open edges) it returns the worktree directly to
  `dormant` (ready queue, preserving `triage_status`); with `--dep` it attaches
  structured dependency edges and sets `required_wait`.
- `dep add` / `dep resolve` / `dep list` / `dep solve [--apply]` build and
  routinely solve the fleet dependency graph — auto-satisfying elapsed `time`
  deadlines, finalized `worktree` blockers, merged/closed `pr` edges, and
  lifted `operator` holds, detecting cycles, ranking `ROTATE READY` by
  transitive downstream unlock count (`blocks_count`), and surfacing shared
  external blockers and legacy unstructured waits.
- `guidance record` / `guidance check [--max-age-hours 4]` enforces the <= 4h
  steward guidance freshness SLA (worktree pull-forward + instruction re-read +
  installed-vs-promoted plugin drift detection).
- `thread upsert <id> --notes "..." --append-notes` appends to existing notes
  without clobbering earlier learnings.
- `claims plan --input -` accepts `agent-worktrees claims show --json` directly
  (`{"outbound": [...], "inbound": [...]}`), flat lists, `{resources: [...]}`,
  `{claims: [...]}`, or `worktree-status-bundle --json` output, classifying
  outbound claims conservatively while reporting `inbound` counts separately.
- `checkpoint render` (`< 2 KB` default) and `tracker render` (`< 15 KB`
  default) enforce strict UTF-8 byte ceilings.
- `tick digest` (`--max-bytes` defaults to `2000` UTF-8 bytes and caps only the
  rendered Markdown content — plain text adds a trailing newline and `--json`
  adds metadata and escaping; supports `--since-sweep <id>`, `--full`,
  `--json`) runs at the start of every recurring ledger-backed tick so each
  tick stays as cheap as possible: it bubbles up **Attention** items
  (`STALE GUIDANCE`, `STALE FLEET SYNC`, waste/unknown worktrees, dependency
  `CYCLE ALERT`, `PR NEEDS ACTION`, `DEP UNBLOCKED`, critical-path `ROTATE READY`,
  open steers, `RECHECK WAITS`, `TRIAGE NEEDED` — both unreviewed dormant and
  unreviewed waiting lines, prioritized above `THREAD` entries so long thread
  lists cannot crowd unreviewed worktrees below the byte cap — `SHARED BLOCKERS`,
  and open or blocked non-main threads) and **Change From Last Time** deltas
  (cross-timezone comparison against the baseline sweep, conservatively
  flagging same-second writes and warning on invalid baseline timestamps) above
  the fold, emits compact **Below the Fold** discovery counts plus a targeted
  lookup (`worktree get <worktree_id>`) and labeled bulk views so nothing is
  overlooked, and supports `tick digest --full` to assemble the complete
  un-truncated audit picture (preserving full verbatim hold/directive/exclusion
  text and thread exit criteria) on demand. Delegate deeper investigation of
  flagged deltas to a bounded cheaper sub-agent rather than dumping raw tables
  into the coordinator's context.

**The ledger tracks steward prose; core services own fresh runtime state.**
Keep `fleet-steward-ledger` focused on steward prose and governance — themes,
root goals, next steps, analyzed dependencies, blocking info, grants/holds,
threads, and steers — rather than reimplementing mechanical process/turn/mux
state tracking. All idle, turn, live, status, and mux readings come fresh from
`agent-worktrees` and `agent-bridge` (requiring current core-service liveness
evidence separately from busy state, never equating mux or cache presence with
busy or live work, and using read-only mux scanning when turn state is unset or
in doubt). Consumer adapters should carry only assertiveness
overrides (such as drive posture, standing grants/holds, and capacity bounds)
and venue-specific inventory (such as extra hosts or services to manage), not
custom state management duplicating these defaults.

**The ledger is an index and working cache, not an authoritative override of
live state.** Rank eligible `required_wait`, `parked-closeout`, and
`parked-resteer` rows from cached passive inventory using the shared rotation
priority order (urgent PR action built from cached PR facts across the full
eligible pool, verified harness dependent count, then oldest `started_at` —
honoring explicit offsets, normalizing naive host-local timestamps by
originating host time zone when known, and falling back to per-host ordering
only when unknown), and verify a bounded slice per tick (advancing a per-host
verification cursor and deferring unchanged blocked rows) against live
candidate Git, provider PR, candidate-scoped `claims show --worktree-id <id>`,
effort Plan/Validation Plan, and the candidate host's native maintenance status
and recorded active holds (see
[round-robin throughput](round-robin-throughput.md#ground-truth-re-verification-never-trust-stale-ledger-designations)).
Scope both Bridge and Worktrees sync inputs to the charter's harness project,
retaining confirmed finalization records for tracked or referenced harness
worktrees while keeping finalized, `expose_agent: false`, child-repository, and
other-harness rows out of standalone rotation (routing only verified child
claims through their owning harness worktree).

**Compact rollover checkpoint (`< 2 KB`) and proactive context-ceiling rollover:**
enforce the charter's configurable **context rollover ceiling** (for example
proactive native context rollover at ~60% prompt usage) before context growth
degrades steady-state ticks, delegating deep target analysis to bounded cheaper
sub-agents so each tick stays minimal. Keep `checkpoint.md` strictly under 2 KB
— storing only the ledger location, charter revision, open thread IDs, active
alerts/waste/overdue steers, and the single next action. Full state stays in the
structured ledger and is queried on demand in O(1) per target. Rolling external
status summaries should likewise enforce a hard byte ceiling (for example
`< 15 KB`) rather than appending unbounded history into one comment.
