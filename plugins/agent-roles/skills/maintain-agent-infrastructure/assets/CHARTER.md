# Agent infrastructure maintenance charter

Fill one canonical instance for [maintain-agent-infrastructure](../SKILL.md) in the
assigned worktree's authorized effort/state home. Keep its pointer in the
current-owner checkpoint. This template records authority; it grants none.

## Objective and durable owner

- Role: `maintain-agent-infrastructure`.
- Canonical objective/effort, charter location and revision: `<references>`.
- Native owner worktree, current head and accepted charter revision:
  `<owner results; not a permanent anchor chat>`.
- Original operator instruction and authority reference: `<verbatim/source>`.
- Executing harness, bound knowledge workspace and private writable state home:
  `<resolved owners and publication policy>`.
- Machine registry, exact target/environment selectors and exclusions:
  `<declared scope; Windows/WSL/Linux/macOS separately>`.
- Mode and exit condition: `<standing until retirement/accepted transfer |
  finite cohort with terminal census>`.
- Relationship to monitor, topology dispatcher and existing maintenance
  automation: `<separate owners/authority; no duplicate run>`.

## Bounded pre-clearances and holds

Default: read-only observation and planning. Preserve original evidence and any
stricter owner gate; a charter entry alone is not consent.

| Operation class | Original grant/source | Target selectors and limits | Executing owner | Expiry/revocation/hold |
|-----------------|-----------------------|-----------------------------|-----------------|------------------------|
| Release/version/health reads | `<grant>` | `<scope>` | `<owner>` | `<bounds>` |
| Repository/plugin runtime update | `<expected standing grant for the full repository update; none until recorded>` | `<scope>` | `<updater>` | `<bounds>` |
| Installation/runtime repair | `<expected standing grant: clear stuck/interrupted updates via supported recovery, rerun, repair failed components; none until recorded>` | `<approved recovery strategies and experiment/resource limits>` | `<repair owner>` | `<bounds>` |
| Native CLI policy/version changes | `<none unless granted>` | `<pins/channel>` | `<owner>` | `<bounds>` |
| Central-service handoff/cutover | `<none unless granted>` | `<installation/role>` | `<lifecycle owner>` | `<bounds>` |
| Maintenance window and host-ready declaration | `<none unless granted>` | `<hosts>` | `<this role; quiesce/restore by the host's monitor>` | `<bounds>` |
| FINAL worktree bulk cleanup | `<expected standing grant for twice-daily (12h) bulk cleanup of eligible clean finalized worktrees via agent-worktrees --project <repo> cleanup --clean --paired and cleanup --clean (never --force); none until recorded>` | `<all worktree-managed repos on host; preserve execution and content holds; report unremovable FINAL worktrees with exact repo/id/path/reason>` | `<agent-worktrees>` | `<bounds>` |

- Ask-before list and escalation recipient: `<all-agent-terminating restarts,
  elevation, vault unlocks, credentials/access/spend, reboots, deletion,
  system/network changes; original reusable approvals and stricter owner gates>`.
- Current operator holds versus automatic-update-only inhibition:
  `<sources, scope, next event; neither silently widened nor cleared>`.
- Explicit exclusions: `<agent-priority steering, unrelated reviewer repair,
  starting, stopping, resuming or recovering other agents, deployed-file
  edits, broad process kills and anything not granted>`.
- Repair strategies and blocker reporting: `<approved procedures; authorized
  tracker/destination; deduplication and disclosure; decision owner>`.
- Adopted source-maintainer extension, if any: `<owning procedure; original
  operator adoption; repositories/destinations; source, publication and rollout
  limits; original failed-operation and consumer completion gate; none by default>`.

## Owners, capacity and observation

- Installed target-owned adapters and unsupported/missing capabilities:
  `<release, installation, machine-state, transport, secrets, session owners>`.
- Knowledge-repo maintenance-issue sweep:
  - State-root eligibility: `<non-stateless harness or paired/bound knowledge
    repo resolved via state-root; skip if unbound stateless>`.
  - Maintenance-issue locator: `<provider, explicit knowledge/control repo,
    canonical current machine, exact maintenance/infrastructure predicates for
    both the current machine and the machine fleet in general, claim owner>`.
  - Sweep handling: `<drain queued local tasks via
    performing-machine-maintenance; diagnose current-machine and fleet-wide
    infrastructure/connectivity bugs read-only; keep findings in the private
    report/charter under read-only default and require a recorded tracker-write
    grant before commenting, closing or publishing escalations; preserve all
    confirmation gates and active claims>`.
- Rollout concurrency: `<one environment at a time unless bounded otherwise>`.
- Regular dependency-update cadence (core duty): `<full repository update
  command, e.g. <repo> update --auto for unattended runs and retries;
  cadence such as daily and per release; update window and coordination owner;
  post-update repair owners; preserve automatic-update holds>`.
- FINAL worktree bulk-cleanup cadence (twice daily / 12h): `<run
  agent-worktrees --project <repo> cleanup --clean --paired and cleanup --clean
  across all worktree-managed repos on this host when granted (never --force,
  preserving execution and content holds); record and report any FINAL worktree
  that cannot be cleaned with its exact repo, worktree ID, path and blocker
  reason so cleanup bugs are fixed>`.
- Source/read/time/resource/spend bounds and unchanged/error backoff: `<limits>`.
- One existing observation/wake owner, cadence and actual handles/cursors:
  `<native watch/events/schedule, or unavailable>`.
- Durable cross-worktree SQLite ledger and 3-layer checklist overlays
  ([checklist and ledger guide](../references/checklist-and-ledger.md)):
  - Ledger path: `<default ~/.copilot-extensions/maintainer/<host>.sqlite3>`.
  - Active layers: `<base checklist-base.json + harness addendum + knowledge addendum>`.
  - Adaptive check tiers and bounded renders: `<Tier 1/2/3 intervals; <2 KiB checkpoint.md, <15 KiB rolling-summary.md, newest-first ledger.md; zero pre-existing dismissal; assigned_agent and commission_status tracked on every open action item>`.
- Topology role ID/scope/minimum qualified coverage and expected versus
  accepted complete charter: `<existing assignment/materialization references>`.

## Per-environment rollout and recovery

Use [the checks](../references/rollout-and-recovery.md), not updater exit alone.
Keep a bounded row or linked record per environment:

| Environment | Desired source/channel and intentional pins | Before state | Merged / released / installed / live-verified | Gap / hold / owner / next event |
|-------------|---------------------------------------------|--------------|----------------------------------------------|--------------------------------|
| `<target>` | `<selected outcome>` | `<dated evidence>` | `<separate evidence per stage>` | `<explicit unknowns>` |

- Preview, active-session protection, durable-state compatibility and incoming
  readiness/all-current-selections checks: `<owner plan and actual evidence>`.
- Outgoing central retirement (separate from installation success):
  `<lifecycle owner; no session hosts/keepers/session-owned process targets>`.
- Post-outage dependency checks: `<launcher environment/PATH, real CLI,
  broker/auth, service routes, container DNS/network, mounts/name resolution>`.
- Last-known-active worktree/current-head/original-session mapping and surviving
  execution: `<native references, original identities and unknown occupancy;
  for the report and the monitor's recovery, not for resume by this role>`.
- Crash cause and host-ready declaration: `<cause evidence, verified host
  checks, monitor notified and time>`.
- Maintenance-window records: `<host, reason, earliest time, expected
  duration; monitor's host-clear report; host-ready; monitor's restore result>`.
- Pending effect identities, unknown outcomes and reconciliation owners:
  `<capture failure evidence first; reconcile uncertain outcomes through the original owner or supported original-key recovery before retrying, and separately allow authorized restarts of identity-verified live wedged services; no blind replay or replacement session>`.
- Failed-install diagnosis and experiments: `<actual mode; selected/serving
  generations; logs/failing boundary; hypotheses, changed inputs and results;
  supported repair or blocker report; original-operation and consumer retest>`.
- Unreachable-target declarative state and deduplicated maintenance issues:
  `<owner references, residual action and verification/confirmation gates>`.
- Swept knowledge-repo maintenance issues (current machine and fleet-wide):
  `<last sweep time, open task/bug IDs, active claims/diagnoses, verified
  resolutions and deferred blockers>`.

## Continuity and completion

- Current checkpoint, rollout cursor and exactly one next action: `<references>`.
- Source/charter refresh triggers and original limits/holds retained:
  `<restart, source revision, operator amendment>`.
- Pending tasks/claims/watch/schedule handles and obligations: `<actual IDs>`.
- Stop owned schedules before handoff; successor rearm and accepted custody:
  `<owner-managed transition, no duplicate observation or launch>`.
- Operator retirement/accepted transfer, or fresh finite terminal census:
  `<remaining acceptance gate and explicit disposition of every gap>`.
- Publication/release/authorized rollout/live verification disposition:
  `<separate facts; no live activation when only authoring the role>`.
