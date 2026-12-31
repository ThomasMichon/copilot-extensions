# Round-robin throughput, vision-aligned legacy triage, and model enforcement

Back to [Monitor agent fleet](../SKILL.md).

When a fleet holds more active worktrees than a host's safe concurrency budget,
leaving completed or blocked sessions parked in live terminal slots starves
other work, while blindly reactivating old dormant worktrees risks advancing
work that runs counter to current visions or burning tokens on superseded
models. This reference defines the **bounded round-robin throughput pattern**,
the **vision-aligned legacy triage gate**, and **launch-time model/effort
enforcement**. It grants no new authority: each effect below still requires the
matching grant in [the charter](../assets/CHARTER.md).

## Bounded round-robin slot rotation

Separate **standing specialists** (indefinite roles such as the fleet monitor,
host infrastructure maintainer, or independent PR reviewer) from **rotating
worktree slots**. Operate inside an explicit concurrency band
(`target_active_min..target_active_max`, capped by host `max_slots` and live
CPU/memory headroom):

### Continuous recurring-cycle round-robin pass

Under a recorded round-robin / planned-lifecycle grant, execute slot rotation
as a standing step on **every recurring tick** rather than waiting for manual
intervention:

1. **Check vacated and below-cap host slots independently per host.** Compare
   active rotating slots on each reachable host against
   `target_active_min..target_active_max`, `max_slots`, and live CPU/memory
   headroom. A memory or slot ceiling reached on one host (for example a
   Windows RAM reserve dip) pauses new launches on **that host only** — never
   halt rotations on another host (such as WSL or Linux) that still has free
   slots and headroom.
2. **Process verified-clean `parked-closeout` candidates.** Verified merged
   worktrees with zero open follow-ups may be finalized and removed through the
   native, non-forced operation without a separate operator approval once every
   safety check passes: confirm each candidate is a **verified, non-finalized
   standalone harness target** (never a child-repository, `expose_agent: false`,
   or other-harness row), verify PR/effort disposition and current intent (no
   remaining acceptance work or open follow-ups), verify settled claims, paired
   worktree joint-cleanup rules, history/artifact preservation, inactive
   liveness, retention gates, exact cleanup scope, and the candidate host's
   native maintenance status and active holds (treating an unavailable read as
   unknown, never clearance), and verify `ahead == 0`, `dirty == 0`, zero open
   PRs, no attributable or uncertain stash WIP in `git stash list` (which is
   clone-wide; leave unrelated owners' entries untouched), and clean claimed
   child worktrees with no hidden attributable stash or unmerged WIP. Unmerged,
   uncertain, unused, conversation-only, or forced removals still require
   explicit operator authorization.
3. **Cycle out idle merged/waiting sessions and retire finished burst ACP
   sessions.** Reclaim slots and RAM from clean milestone-complete or
   externally-waiting headed sessions and finished headless burst/triage ACP
   sessions (details below).
4. **Sync the central fleet status cache, solve the dependency graph, and rotate
   from the full inactive harness pool oldest-first (never scan `dormant`
   alone).** On every tick, scope **both** the Bridge feed and the Worktrees
   snapshot to the charter's harness project, retain confirmed finalization
   records for tracked or referenced harness worktrees (looking up missing
   tracked/referenced IDs on their owning hosts within the tick budget and
   recording only confirmed terminal statuses so `dep solve` unblocks
   dependents even when a finalized checkout disappears between ticks), exclude
   child-repository, `expose_agent: false`, and other-harness rows from
   rotation before passing both feeds to
   `fleet_steward_ledger.py sync --bridge-fleet ... --worktrees-fleet ...`,
   and recheck existing ledger rows against the verified harness target set
   before selection (never rotating finalized rows). Then run
   `fleet_steward_ledger.py dep solve --apply` so expired time waits,
   finalized upstream worktrees, merged PRs, and lifted holds automatically
   re-queue blocked dependents. When ranking candidates by `blocks_count`,
   count only **verified harness dependents** (keeping real out-of-scope
   prerequisites as blockers without letting stale child or other-harness rows
   skew rotation priority). Rank the **full eligible pool** from cached passive
   inventory first (building PR urgency from cached PR facts across the full
   eligible pool and treating both the 4-entry `PR NEEDS ACTION` and 6-ID
   `ROTATE READY` digest lines strictly as discovery hints): order by urgent PR
   action, then verified-harness `blocks_count` descending, then **oldest
   `started_at` first** — honoring explicit timestamp offsets (such as UTC `Z`)
   when present, normalizing naive host-local timestamps with the originating
   host's time zone when known, and falling back to per-host oldest-first
   ordering only for naive timestamps whose origin time zone is unknown. Verify
   and re-triage candidates in this shared priority order within a **bounded
   per-tick sweep**, carrying a **per-host verification cursor** forward across
   ticks and deferring rechecks of unchanged blocked rows until their blocker
   changes or their next check is due (so unchanged blocked rows cannot starve
   runnable work behind the cap). Always run current-intent vision triage
   (`triage_status`) **before** resuming or batch-finalizing any candidate so
   `parked-superseded` worktrees are never resumed automatically. Select the
   highest-priority triaged candidate (`triage_status = aligned` or explicitly
   re-steered `parked-resteer`), reactivate it directly on its target host via
   `agent-worktrees embody --worktree-id <id> --resume-head --ensure-mux` with
   explicit launch-time CLI overrides for the charter's required model and
   reasoning effort (using a **login shell `bash -lc`** on Linux/WSL so user
   `PATH` resolves `~/.local/bin/copilot` rather than a non-login shim), and
   verify liveness and runtime metadata. If a single worktree's resume fails,
   record and route the literal error to the host maintainer and keep rotating
   the remaining eligible candidates in the same tick.

### Ground-truth re-verification (never trust stale ledger designations)

The steward ledger is a working index and cache — **never** treat prior
`required_wait`, `parked-closeout`, `parked-resteer`, or free-text
`external:*`/`operator:*` dependency descriptions copied from a worker's `/exit`
note as authoritative truth across sweeps. Workers routinely exit with stale
blocker prose, unreconciled local `pr=open` tracking after a merge, or
accumulated terminal claims that prevent finalization while the underlying work
is already done or unblocked.

Rank eligible non-finalized harness worktrees from cached passive inventory
using the **shared rotation priority order** (urgent PR action built from
cached PR facts across the full eligible pool, verified harness dependent
count, then oldest `started_at` — honoring explicit offsets, normalizing naive
host-local timestamps with the originating host's time zone when known, and
falling back to per-host ordering only when origin time zone is unknown), then
verify a **bounded slice per tick** while advancing a **per-host verification
cursor** and deferring rechecks of unchanged blocked rows until their blocker
changes or their next check is due:

1. **Reuse the tick's passive roster and verify only the selected candidate:**
   do not invoke project-wide `list --classify --json` (which can wake the
   status monitor or return published snapshots instead of live Git state).
   Instead, read the candidate's own worktree record, run
   `agent-worktrees --project <project> claims show --worktree-id <id> --json`
   against the candidate's exact host, project, and worktree ID (never omit
   `--worktree-id`, which can read the steward's own checkout), and check that
   candidate's local Git state (`ahead`, `dirty`, attributable stashes) and
   live provider PR state directly. Keep status-cache `open_prs` strictly as a
   discovery hint.
2. **Verify against current intent, native maintenance status, and active holds:**
   re-triage the candidate against the owning effort's current Goal, Plan, and
   Validation Plan on the default branch before any automatic resume or batch
   finalization, and check the candidate host's **native maintenance status and
   recorded active holds** (treating an unavailable maintenance or hold read as
   unknown, never as clearance to resume or finalize).
3. **Challenge "waiting on a person" claims against active authority:** before
   preserving any `operator:*` or human-review wait, check active `grants_holds`
   and the target repository's dynamically discovered PR policy (such as
   `pr-self-merge` / agent-reviewed rules, where advisory comment-only prose
   with zero open blocking findings is not a human gate). When recorded
   authority already covers the action, clear the bogus wait and — **only under
   a matching steward steering grant** — steer the owning session to execute it
   (without a matching steering grant, such as in a read-only sweep, report the
   verified next action instead of messaging the owner).
4. **Act on verified disposition in shared priority order:**
   - *Verified-clean closeout candidates* -> once target-set, PR/effort
     disposition, zero open follow-ups, claims, pairs, history/artifacts,
     liveness, retention, exact cleanup scope, and native hold checks pass,
     finalize and remove through the native, non-forced operation (step 2
     above) without a separate operator approval and without spending a
     rotation slot.
   - *Owners that still need reconciliation or settlement* (merged tracked PR
     still needing local reconciliation, unsettled owned claims, or remaining
     effort closeout) -> once current-intent triage and hold checks clear the
     candidate for reactivation, wake the owning harness session in shared
     priority order (urgent PR action, verified dependent count, then age) to
     run `agent-pull-requests complete --worktrees-command <path-to-agent-worktrees>`
     (only when a merged tracked PR actually needs local reconciliation),
     settle owned PR/child claims through owner-scoped settlement where
     available (note that `agent-worktrees claims sweep` previews only and
     `--apply` is project-wide, requiring separate project-wide sweep
     authority), settle verified claimed children bottom-up, and `finalize`
     only after the [Complete or Park](path-to-finalization.md#path-to-finalization)
     gates pass.
   - *Host or tooling hygiene defect* (such as a stale 0-byte `index.lock`,
     missing cache, or runtime error) -> route directly to the host
     infrastructure maintainer instead of parking behind an `operator-gate`
     label.
   - *Verified Tier-1 operator gate* -> confirm no unblocked slice remains and
     emit one concise, standalone decision packet naming the single missing
     operator action.

### Per-slot milestone and cycle-out rules

1. **Drive milestone-bounded slices.** Each rotated-in completion worktree
   executes one concrete, reviewable slice: implement, obtain independent
   review and green checks, land through normal merge and post-merge cleanup
   until clean on the default branch, update its effort journal and status
   follow-up, and signal readiness for controlled cycle-out rather than camping
   idle in an active slot.
2. **Verify clean state before headed cycle-out and retire finished burst ACP
   sessions.** Under a recorded planned-lifecycle or round-robin rotation
   grant, keep headed CLI milestone cycle-out and headless ACP retirement
   distinct so neither blocks the other:
   - **Headed CLI milestone or waiting cycle-out:** when a rotating completion
     agent finishes its milestone cleanly on the default branch (`ahead == 0`,
     `dirty == 0`, no attributable or uncertain stash WIP in clone-wide
     `git stash list` while leaving unrelated owners' stash entries untouched,
     no dirty or unmerged claimed child worktrees, idle at its prompt — never
     mid-turn — and zero owned background watches, schedules, or helpers),
     issue a graceful `/exit` (graceful session exit) and verify the session
     exited — whether or not an external gate remains. **Safe mux targeting
     (never pass bare `-t %N` to per-session mux servers such as Windows
     `psmux`):** unlike single-server `tmux` where `%N` pane IDs are globally
     unique, per-session muxes such as `psmux` run one independent server per
     session where every session's first pane is `%1`. Running `psmux send-keys
     -t %1` from inside the monitor's own mux session routes `/exit` directly
     into the monitor's own pane instead of the target. Always pass the
     explicit session target (`-t <mux_session>`, e.g. `-t wt-<worktree-id>`),
     assert `<target_session> != <caller_session>` before any `send-keys`
     `/exit`, and never pass a bare session-unqualified `-t %N` to `psmux`.
     Record every non-FINAL exit through `fleet_steward_ledger.py worktree cycle-out <id>` so it never
     strands an unblocked agent in a false rest state:
     - **No active dependency:** omit `--dep` -> sets `disposition = dormant`,
       clears `wait_class`/`blocker`, preserves `triage_status`, and places the
       worktree directly back into the round-robin queue (`ROTATE READY`).
     - **Explicit dependency:** pass one or more `--dep <kind>:<ref>` flags
       (`worktree`, `pr`, `time`, `promotion`, `operator`, `external`) ->
       records directed edges in `worktree_dependencies` and sets
       `disposition = required_wait` so `dep solve --apply` automatically
       resumes the worktree as soon as its dependency clears (and prioritizes
       upstream blockers by downstream fan-out).
   - **Finished headless burst/triage ACP sessions:** independently of headed
     milestone PRs or external gates, explicitly retire/end any headless burst
     or read-only triage ACP session as soon as its bounded turn finishes so
     idle burst sessions never accumulate RAM or occupy host slots.
   - Rotate the next qualified dormant worktree into the vacated slot. Never
     force-kill an active turn or discard uncommitted work during routine
     rotation.
3. **Fast-park blocked rotations.** If a rotated-in worktree confirms a hard
   external or operator dependency with no remaining unblocked local slice,
   record the named dependency in the ledger (`required_wait`), do not trigger
   documentation-only churn loops, and cycle the session cleanly out via
   graceful `/exit` (or explicit ACP retirement) so the slot serves unblocked
   work immediately.

## Vision-aligned legacy worktree triage (pre-reactivation gate)

**Never reactivate an older or long-dormant worktree blindly.** Before resuming
or embodying a dormant worktree -- especially one predating recent vision
revisions, architectural simplifications, or repository restructurings --
inspect its current charter, unmerged commits (`ahead`), uncommitted files
(`dirty`), linked effort README, and tracking issues against the repository's
current committed visions and active trajectories on the default branch.

Record the triage result in the dedicated `triage_status` field of the
`worktrees` table (`worktree upsert --triage-status <value>`, queried via
`worktree list --triage-status <value>`) while preserving the worktree's
lifecycle `disposition` (`dormant`, `required_wait`, etc.) unchanged. Every
worktree starts at `unreviewed` until audited; subsequent rotation sweeps read
`triage_status` back before reactivating any dormant worktree so gated
worktrees are never auto-reactivated:

| `triage_status` | Evidence | Action |
|---|---|---|
| `unreviewed` | Not yet audited against current visions | Run this pre-reactivation gate before embodying or resuming |
| `aligned` | Charter and next planned slice match current visions and active trajectories with no contradiction | Eligible for round-robin rotation; include a mandatory first-step vision-alignment check in its reactivation relay/seed |
| `parked-resteer` | Underlying goal stays valid, but unmerged commits, dirty files, or assumptions predate newer decisions or overlap another live owner | Hold out of automatic rotation until explicitly re-steered; instruct the agent to reconcile stale WIP against current visions before committing or discarding anything |
| `parked-superseded` | Work runs counter to current visions, duplicates a newer owner's landed architecture, or consists of retired automated-sync leftovers | **Block automatic reactivation** and present an evidence-backed closeout packet to the operator |
| `parked-closeout` | Clean (`ahead == 0`, `dirty == 0`), zero open PRs, no attributable or uncertain stash WIP in clone-wide `git stash list` (leaving unrelated owners' entries untouched), and all claimed child worktrees clean with no hidden attributable stash or unmerged WIP; work already landed or inert qualification complete | Batch for clean finalization without occupying an active round-robin slot; if a seemingly clean worktree or any claimed child has attributable or uncertain stash WIP, preserve it without modifying it and vision-triage for salvage or operator decision rather than silently discarding it on finalize |

### Five-step closeout for counter-course worktrees

Discarding superseded WIP, resetting branches, abandoning efforts, closing
tracking issues, forcing cleanup, or disposing of unmerged, uncertain, unused,
or conversation-only worktrees always requires explicit operator authorization
(distinct from native, non-forced finalization and removal of a verified merged
worktree with zero open follow-ups). Once the operator authorizes
salvage-and-abandon closeout for confirmed counter-course or superseded
worktrees, execute or drive five ordered steps per worktree:

1. **Salvage.** Inspect all unmerged commits, dirty/untracked files,
   `git stash list` (clone-wide: scope to entries attributable to this
   worktree or its branch, preserve uncertain entries without modifying them,
   and leave unrelated owners' entries untouched), and any claimed child
   worktrees (including each child's commits, working tree, and attributable
   `git stash list` entries) against the current default branch and active
   peers. A seemingly clean worktree or claimed child with attributable or
   uncertain stash WIP must be vision-triaged and preserved for salvage or
   operator decision rather than silently discarded on reset or finalize.
   Salvage genuinely useful, non-superseded code or design findings through a
   normal reviewed PR or a documented note on the superseding tracking issue;
   confirm explicitly when nothing unique remains.
2. **Protect shared efforts.** Never abandon a shared active effort still owned
   by live peers. Mark an effort abandoned only when it is solely owned by the
   superseded worktree and no live acceptance remains.
3. **Close solely-owned tracking issues.** Comment with supersession evidence
   and close tracking issues solely owned by the superseded slice; leave shared
   umbrella trackers open and updated.
4. **Cleanly reset the working branch.** Reset the superseded branch to the
   current default branch and remove superseded uncommitted artifacts only
   after steps 1-3 succeed.
5. **Finalize and cycle out.** Run the workspace owner's normal finalization
   flow, confirm parent claims settle to at-rest, and gracefully exit the
   session once finalized.

Automated system-sync leftovers with zero open PRs, zero non-generated dirty
files, no attributable or uncertain stash WIP in clone-wide `git stash list`
(leaving unrelated entries untouched), and no claimed child-worktree WIP may be
verified read-only and batch-reset/finalized under the same operator closeout
grant without spawning a full conversational agent per leftover.

## Launch-time model and reasoning-effort enforcement

Resumed CLI sessions commonly retain the historical model and reasoning effort
stored when the session was originally created, even after machine-level
defaults advance. When [the charter](../assets/CHARTER.md) specifies a
`Model requirement` (including reasoning effort):

- **Enforce at launch time.** Pass explicit model and reasoning-effort CLI
  override flags on every reactivation or embody invocation rather than
  assuming ambient user settings override a resumed session, and verify both
  live runtime model and reasoning-effort metadata after startup.
- **Upgrade live legacy sessions non-disruptively.** Compare **both** the
  selected model and reasoning effort of every running session against the
  charter's `Model requirement`. When an already-running session uses an older
  model **or** a different reasoning effort than required (including a session
  already on the required model but running at a lower effort level), queue the
  needed model and/or reasoning-effort update non-disruptively for turn
  completion or next model request (preserving conversation history via the
  long-context tier when prompted rather than truncating or interrupting an
  in-flight turn) and verify **both** model and reasoning effort on the next
  observation.

## Authority boundaries

Codifying round-robin rotation, legacy triage, and model enforcement grants no
automatic effect authority. Round-robin cycle-out and reactivation require
recorded reactivation and planned-lifecycle grants; model override requires a
recorded `Model requirement`; verified merged worktrees with zero open
follow-ups may be finalized and removed through the native, non-forced
operation without a separate operator approval once all PR/effort disposition,
claims, pairs, history/artifacts, liveness, retention, exact cleanup scope, and
explicit-hold checks pass; and any branch reset, WIP discard, effort
abandonment, issue closure, forced cleanup, or disposal of unmerged, uncertain,
unused, or conversation-only worktrees requires explicit operator authorization
and preserves existing review, safety, and ownership gates.
