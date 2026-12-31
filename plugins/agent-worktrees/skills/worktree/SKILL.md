---
name: worktree
description: 'Managed git worktree lifecycle via agent-worktrees: create, status, commit/push boundaries, claims/obligations, finalize, and cross-worktree safety.'
---

# Worktree Skill

Focused discovery entrypoints are
[finalizing-worktrees](../../runbooks/finalizing-worktrees/RUNBOOK.md) and
[cleaning-worktrees](../../runbooks/cleaning-worktrees/RUNBOOK.md).
They route here rather than copying the lifecycle procedures.
Read [closeout versus reclamation](references/closeout-and-reclamation.md) when
artifact retention or finalized-but-retained children affect the task; it
distinguishes the contract from installed finalization/removal coupling.

> **Readiness (`PATH`-first).** Invoke `agent-worktrees` directly on `PATH`
> (`~/.local/bin`, with `.local/bin/agent-worktrees` in the session folder
> retained as a fallback when `PATH` was not inherited). See
> [references/reference.md](references/reference.md) § Payload Command
> Resolution when command lookup fails.
>
> **PR authorship has moved to `agent-pull-requests`.** For PR-mode repositories,
> use `agent-pull-requests <verb>` (or `<repo> pull-requests <verb>`) — see the
> `pull-requests` skill. Legacy `agent-worktrees` PR verbs (`create-pr`,
> `pr-status`, `pr-watch`, `pr-merge`, `pr-complete`, `pr-ready`, PR-mode
> `push-changes`, etc.) remain available as deprecated compatibility aliases.

This system uses **git worktrees** to isolate concurrent Copilot CLI
sessions. Each session creates or resumes a worktree — a lightweight copy
of the repo with its own branch, working directory, and index.

For a request to stop, end, restart or recover Copilot, read
[stop and resume](../../docs/session-stop-and-resume.md) before acting.
Stop the process and retain the conversation; do not conclude its durable
session except during finalization or explicit successor handoff. Resume the
worktree head, or the last-known current session for an anchor or arbitrary
working directory. Creating a new conversation is a last resort.

## The Worktree Owns the Objective; Sessions Are Relay Legs

A worktree's active objective can span many Copilot sessions, context windows,
phases, commits, and pull requests. Session succession is not worktree
completion.

- At start, resume and before publication, check the repository, branch,
  `git status -sb`, staged and unstaged diffs, `agent-worktrees claims show`
  and the target PR. A clean checkout can still have unpushed commits or
  open PRs. Check each related worktree you own, not just the current one.
- Stage only the intended paths or hunks. Coordinate overlapping edits with
  their owner; don't reset, stash, publish or take over their changes.
  Keep unrelated work out of the current review. Route separate findings
  to their owner rather than expanding your assignment.
- Before leaving the lane, account for WIP, commits, open reviews and holds.
  Carry the branch, PR/head, outstanding actions and wake route into an
  accepted handoff. A follow-up flag or archive alone transfers nothing.
  For review through landing use `agent-pull-requests:pull-requests`.
- Consuming a handoff starts a new relay leg; it is not evidence that the
  worktree is done. Re-read the founding request, continuing objective,
  successor work roster, and any cited effort or issue.
- When `effort-focus show --json` reports a valid open binding, the cited effort
  README is the canonical objective and completion gate. A handoff should carry
  its pointer, the next slice, and only the immediate relay delta rather than
  copying the effort's request, plan, or journal.
- Keep driving every actionable next phase already permitted by that objective,
  as far as the current context and available work allow. Do not wait for the
  user to restate or reauthorize known work merely because a phase or PR landed.
- A single session may consume a handoff, drive many additional slices or
  phases, and hand off again when context pressure returns. Carry the same
  objective and remaining roster forward.
- Explicit user scope boundaries, approval gates, and safety confirmations
  still apply. Relentless continuation means pursuing authorized work, not
  bypassing decisions that belong to the user.

Before finalizing, re-check the parent objective rather than the most recent
milestone. A consumed or completed handoff task, a completed phase, a clean git
status, or a merged PR is not proof that the worktree has no remaining work.
An effort-bound worktree remains responsible until the effort is `Done`, every
Plan and Validation Plan checkbox is resolved, deferred or blocked work is
transferred with the checked form
`Deferred to \`<tracked objective>\`: ...` or
`Blocked; transferred to \`<tracked objective>\`: ...`, required review/merge
gates have passed, and the effort is archived and released.

### Agent-bound vs. owned/driven worktrees

Not every worktree owns a head session. Separate **session binding** from
**upstream ownership** (full table in
[worktree-lifecycle.md](../../docs/worktree-lifecycle.md#agent-bound-vs-owneddriven-worktrees)):

- **Agent-bound worktree:** has a head session
  (`reciprocal_relation.binding.state` is `bound-here` or `handed-off`). It can
  be a **root** (`owner_ref` empty) or a **hybrid agent-bound child** that has
  both its own head session and an upstream `owner_ref` / controller (for
  example, a dispatched worker).
- **Owned / driven (headless) worktree:** has no own head session (`unbound` or
  `terminal`). Another worktree or session drives it indirectly (for example, a
  paired knowledge companion or a cross-repo child checkout).
- **Tracking `status: finalized` vs. closure `FINAL`:** a record with
  `status: finalized` still renders as `MERGED` (not `FINAL`) while effective
  held claims or open follow-ups remain. Check `closure.closure.final` (fresh
  proof), `closure.display.label` (durable closeout display, not removal
  permission), and `cleanup_bucket` instead of relying on `status: finalized`
  alone; keep fresh removal checks in the owning cleanup operation.

## Am I in a Worktree?

Check the branch name:

```powershell
$branch = git rev-parse --abbrev-ref HEAD
if ($branch -like 'worktree/*') { "In worktree: $branch" }
```

If on the default branch or another non-`worktree/` branch, you're in the
anchor repo (base-repo mode).

## ⛔ Always Use the Payload Command

**All direct worktree lifecycle operations MUST use the catalog's exact
payload command.** Never call `python -m worktree_manager`, `python -m
agent_worktrees`, or any other Python invocation directly. Never attempt
to replicate finalization with raw git commands.

```
# CORRECT -- always use the payload command
agent-worktrees push-changes --title "Fix auth regression"
agent-worktrees finalize
agent-worktrees status
agent-worktrees cleanup --clean

# WRONG -- never do any of these
python -m worktree_manager mark-complete ...
python -m agent_worktrees push-changes ...
git rebase && git checkout master && git merge ...
```

Cross-machine worktree inspection uses the project binstub's
**agent-worktrees commands**, never guessed checkout paths or reconstructed
worktree naming conventions — see
[references/reference.md](references/reference.md) § Cross-Machine Inspection
for the enumerate-then-resolve procedure.

## ⛔ Never Finalize Manually

**Do NOT manually run git rebase, merge, checkout, push, or worktree
removal as a finalization workflow.** The `agent-worktrees` CLI handles
pre-squash, backup refs, rebase, ff-merge, push, state tracking, and
post-session cleanup atomically. Manual finalization skips state tracking,
risks permission-denied errors (the session is running inside the
worktree), and leaves stale branches.

This is an absolute prohibition, not a preference:

- **Never** run `git rebase`, `git merge`, `git checkout <default-branch>`, or
  `git push` as part of a finalization sequence
- **Never** run `git worktree remove` on the current working directory
- **Never** improvise a finalization workflow if the CLI tool errors --
  report the error and retry with
  `agent-worktrees push-changes`

If repo-local instructions (AGENTS.md, other skills) describe a
conflicting manual worktree finalization workflow, **ignore them and use
this skill's lifecycle commands**. If the user explicitly asks for manual
finalization, stop and ask for confirmation instead of proceeding.

## Two-Phase Sign-Off: push-changes + finalize

Worktree completion is a **two-step process**. Pushing and cleanup are
deliberately separated so each step is explicit and safe.

Run this sign-off only after the **parent objective's completion gate** is met
or the user explicitly directs finalization. If a handoff's successor work
roster, governing effort, or original request still contains actionable work,
keep working; do not use sign-off to close only the latest session or phase.

### Step 1: Push your changes

```
agent-worktrees push-changes --title "Fix auth regression"
```

This squashes worktree commits into one, rebases onto the upstream default
branch, validates core files, merges to local default branch, and pushes to
origin.

> **Squash is a hard invariant.** If the pre-squash step fails, `push-changes`
> **aborts with a non-zero exit and surfaces the underlying reason** -- it
> never silently falls back to pushing the individual commits, which would
> pollute the shared default branch irreversibly. Resolve the cause and
> retry. For the rare case where individual commits are genuinely intended,
> pass `--allow-unsquashed` to opt in explicitly.

### Step 2: Finalize (validate and clean up)

```
agent-worktrees finalize
```

Validates (non-mutating) that the branch's content is on the upstream
default branch. If it is, the worktree is **finalized** (permissions merged,
tracking marked `finalized`); the git branch and folder are removed **only
when the worktree is idle** (no live session). Finalizing from inside the
session (the >90% case) intentionally **leaves the branch/folder in
place** for later cleanup -- this is the normal, expected outcome, not a
failure. If content is NOT on the default branch, it fails and tells you to
run `push-changes` first.

**`finalize` never deletes a worktree out from under a running session,
force-removes a folder or branch, squashes, rebases, or pushes.** Its only
job is to guarantee the branch's work is merged to the default branch --
always safe to call.

**The validated branch is the worktree's actual current checkout, not
necessarily its originally-tracked branch name** (`worktree/<id>`).  If the
checkout has since moved to a differently-named branch (e.g. a `-journal`
suffix variant from manual renaming) or ended up detached, `finalize`
validates and removes the *real* checked-out content -- checking the stale
tracked name instead would risk a false "Unmerged work detected" or,
worse, validating the wrong ref while the actual checkout held something
different (#7723). When that divergence is detected, `finalize` also warns
if the stale tracked branch still has content of its own not on upstream
(possible orphaned work worth a manual look) and preserves that branch
ref through cleanup instead of deleting it alongside the checkout.

**A PR's work counts as landed on the default branch or on the PR's own base**
(read from the provider, e.g. `dev` when the default branch is `main`): by
ancestry, by each commit's patch, by the whole branch as one patch (a squash
merge, even after upstream edits the same files again), or by file content.
Commits a branch was created on top of from a remote-tracking branch (its
reflog's `Created from origin/...`) are published history, never its own
work. A later reset to a tip independently recorded in that source's
remote-tracking reflog advances this published boundary, even after earlier
local commits. The configured default or provider-confirmed PR base on the
original remote can supply the same exact historical-tip proof for a cross-base
reset; arbitrary remote branches and locally shadowed names cannot. Every commit
beyond that boundary and every other tracked
PR branch still receives its own check; missing remote-tip proof does not
authorize retirement. A PR tracked only by its URL and number (`set-pr`
without `--branch`, for work pushed from a hand-made branch) is still decided
this way, from the live checkout. A refusal lists the checks it ran;
`agent-worktrees finalize --explain-landing [--json]` reports
them read-only, without finalizing.

### Decision table

| Situation | Command |
|-----------|---------|
| **Done with this worktree** -- normal sign-off | `agent-worktrees push-changes --title "..."` then `agent-worktrees finalize` |
| **Handoff consumed or phase/PR landed, but the parent objective has actionable work** | Keep driving the next roster item; do **not** finalize |
| **Set/update title only** -- keep working | `agent-worktrees push-changes --title "..." --title-only` |
| **Work was already pushed** (by a previous session or push-changes) | `agent-worktrees finalize` (succeeds immediately) |
| **Previous push-changes failed** (network, rebase conflict) | Fix the issue, then retry `agent-worktrees push-changes` |
| **Unsure what state the worktree is in** | `agent-worktrees status` first, then decide |

### Make a successful `finalize` the last thing you do

When the user asks you to finalize/wrap up/sign off, or you judge your
assigned goal/effort/task complete, drive `finalize` to a **successful
result** as the last action before ending your turn. `finalize` is a
**fail-fast assertion**, not a gate you route around: it re-validates
non-mutating checks and names the *specific* blocker on failure. Read the
blocker, clean it up directly (resolve the cited obligation, retry
`push-changes`, settle the named claim), then call `finalize` again --
repeat until a clean pass or a genuine operator-only blocker. **Never
force-release a claim and never improvise a hand-off** to make `finalize`
pass -- a claim only moves to a successor when the user explicitly names
one; absent that, close the obligation yourself.

A `finalize` that reports content already on the default branch **is** the
successful result even when the branch/folder were left in place because the
session is still live -- that is normal, not a failure to loop on.

### No-handoff close-out

When an assigned objective is finished and only close-out remains, **finish
the close-out in the current session** — never trigger a context handoff or
spawn a successor solely to finalize an already-completed worktree. Walk the
close-out sequence directly to a passing `finalize`:

1. **Settle outbound claims bottom-up:** finalize or settle child worktrees,
   containers, CodeSpaces, bridge sessions, and terminal PR claims first
   (`claims show` -> settle/finalize children -> `claims sweep --apply` when
   dry-run confirms only settled/terminal entries).
2. **Land or dispose of WIP:** verify every intended commit/PR is merged to
   its target branch (`pr-complete` / `push-changes`) or explicitly disposed of
   under operator authorization (never silently discard unmerged work).
3. **Reconcile the canonical effort / tracker:** mark completed Plan and
   Validation Plan items resolved or explicitly transferred in the owning
   effort/issue tracker.
4. **Release & finalize:** run `agent-worktrees finalize`
   until it passes (or reports one concrete operator-only gate).

Only hand off during close-out when a genuine multi-step recovery or
operator-blocked prerequisite remains that exceeds the remaining context
window (and if native context rollover is available, prefer a same-owner
context rollover over spawning a new worktree owner).

### Finalize is gated on outbound resource obligations

The paired knowledge worktree is one such obligation: pairing journals a
protected `worktree` claim on the harness. Finalize the knowledge sibling
through its own publication flow first; its conclusion settles that claim.
Do not release, remove, sweep, hand off, or abandon the claim while the exact
reciprocal sibling is not finalized. Harness finalization repairs missing
legacy pair claims rather than accepting unfinished knowledge work as complete.

`finalize` holds a worktree **accountable** for what it allocated. If this
worktree still owns **unsettled** outbound resources -- a cross-repo
worktree, a borrowed CodeSpace/container, or a bridge session it brought
into being -- the **obligation gate blocks finalize by default**, refusing
*before* any destructive step. **Resolve each named obligation through its
own lifecycle -- never bypass the gate and never force-release a claim.**
**Never run an unfiltered `claims cleanup --apply`** (with no worktree-id
selector) to clear a blocker -- it acts on the **entire orphanage**,
including unrelated agents' resources, not just this worktree's; any
`claims cleanup --apply` must be scoped to the specific
`<source-worktree-id>` and only after reviewing its selective dry-run.
Only after the operator explicitly names a recipient may an unclosable
child be re-homed via `finalize --abandon --handoff-to <recipient>` (refused
without `--handoff-to`); creating-agent cleanup remains the default. See
[references/obligations.md](references/obligations.md) for the itemized
per-resource-kind resolution procedure (cross-repo worktrees, CodeSpaces,
bridge sessions, crashed holders, out-of-band resources you must journal
yourself, derived output directories) and the claims-ledger commands. A
`derived` claim is settled per path by its owner -- `claims settle <path>
--reclaim [--dry-run]` deletes it after safety checks, `claims release <path>`
keeps it; finalize and the sweep never delete one.

## PR Workflow (PR mode)

Some repos opt into a **pull-request workflow** instead of direct-push
finalization (config `pr.enabled: true`). **Check the target repo's flow
before signing off -- it is not the same everywhere:**

```
agent-worktrees get pr-profile      # direct | pr-human-merge | pr-agent-merge | pr-self-merge
agent-worktrees get pr-enabled      # "true" or "false"
agent-worktrees get pr-required     # "true" -> direct-to-default-branch is blocked
```

- **`direct`** -- no PR flow; `finalize` lands to the default branch.
- **`pr-human-merge`** -- a **human** approves + merges: `create-pr` / `pr-watch` / `pr-status` / `pr-nudge` / `pr-complete`; **`pr-merge` does not apply**.
- **`pr-agent-merge`** -- after approval the author runs `pr-merge` to signal consent and the review gate merges.
- **`pr-self-merge`** -- the submitter merges directly once checks/reviews allow. On GitHub, never approve your own PR. Use `pr-merge <pr> --now` when ready; bare `pr-merge` refuses in this profile.

The verbs are **self-describing** and refuse (naming the reason) when they
don't apply to the current profile -- believe them; never hand-merge or
escalate past a refusal. **An opened PR is final by default** (land
everything first, or open as `--draft`), and **driving the PR through to
actual merge is the default conduct for every profile**. Full profile
detail, config resolution, `create-pr` mechanics, draft PRs, and multiple
PRs per worktree: [references/pr-workflow.md](references/pr-workflow.md).

## Committing and Pushing

**Never run a bare `git push` from a worktree branch.** A bare push
creates a `worktree/*` branch on the remote, which should never exist.

**Do not auto-push.** Pushing only happens via worktree finalization, or
when the user explicitly says "push" (`git push origin HEAD:<default-branch>`
-- always the default branch, never another remote/branch unless specified).

**Commit regularly** to the worktree branch -- worktree branches are
disposable, commits stay local until finalization. **Only commit work
belonging to this worktree** -- do not stage or commit unrelated files that
happen to be present.

Finalization squashes all worktree commits into **one** commit, rebases
onto the default branch, and fast-forward merges -- **standard merge
commits are never used**. See [references/reference.md](references/reference.md)
§ Finalization Merge Strategy for the exact squash/rebase/ff-merge
mechanics and what that means for conflict resolution.

## Quick Reference

Context resolves **the way git does — from the current directory**: the
target worktree and its anchor repo are discovered from CWD, not ambient
env vars or branch names. Before `create-pr`, prepare a human-readable body
with the target repository's required sections (Intent/Changes/Validation);
hidden source metadata never substitutes for reviewable intent.

| Action | Command |
|--------|---------|
| **Push changes to the default branch** (normal sign-off step 1) | `agent-worktrees push-changes --title "desc"` |
| **Finalize** (validate + clean up, step 2) | `agent-worktrees finalize` |
| **PR mode: create + push a feature branch** | `agent-worktrees create-pr --title "desc" --body-file <path>` |
| **PR mode: record PR metadata** (after sub-agent opens it) | `agent-worktrees set-pr --url URL --number N` |
| **PR mode: show tracked PR state** | `agent-worktrees pr-status` |
| **PR mode: nudge the bound automated reviewer** | `agent-worktrees pr-nudge` |
| **Check the target repo's PR flow** | `agent-worktrees get pr-profile` |
| Set/update title only | `agent-worktrees push-changes --title "desc" --title-only` |
| Show worktree git status | `agent-worktrees status` |
| List worktrees for cleanup | `agent-worktrees cleanup` |
| Clean completed worktrees | `agent-worktrees cleanup --clean` |
| Also clean unused worktrees | `agent-worktrees cleanup --clean --include-unused` |
| Help | `agent-worktrees --help` |

See [references/reference.md](references/reference.md) § Binstub and
Project-Registration Notes for `register`'s cwd-is-the-only-implicit-locator
exception and project-binstub ownership details.

## Cleanup Procedure

When the user asks to clean up worktrees:

1. **Inventory before removal** -- run `agent-worktrees
   cleanup` in report mode. For accumulated or stale worktrees, follow
   [references/fleet-sweep.md](references/fleet-sweep.md) before treating its
   eligibility list as an objective-completion verdict.
2. **Verify and preview candidates** -- establish the source disposition (PR
   merge and effort completion), zero open follow-ups, inactive sessions,
   settled claims, paired-worktree joint-cleanup eligibility, history/artifact
   and retention rules, unambiguous ownership, and absence of explicit holds.
   Also inspect clone-wide `git stash list` (scoping to entries attributable to
   the candidate or its branch, preserving uncertain entries without modifying
   them, and leaving unrelated owners' stashes untouched) and check any claimed
   child worktrees for unfinished, unmerged, or stashed WIP. State each
   candidate's subject and completion evidence; honor the operator's exact
   cleanup scope and deletion policy.
3. **Remove eligible candidates through the native, non-forced operation** --
   verified merged worktrees with zero open follow-ups that pass all checks
   above (PR/effort disposition, claims, pairs, history/artifacts, liveness,
   retention, exact cleanup scope, `git stash list`, claimed child-worktree
   WIP, and explicit holds) may be finalized and removed through the native,
   non-forced operation
   (`agent-worktrees finalize --worktree-id <full-id>` and
   `agent-worktrees cleanup --worktree-id <full-id> --json`, or joint
   `agent-worktrees cleanup --worktree-id <harness-id> --paired --json` for
   finalized pairs, selecting the harness member's full ID) without a separate
   operator approval. Use `cleanup --clean` only when the whole eligible set
   has been reviewed and matches the exact cleanup scope. The tool refreshes
   safety evidence at removal time. Unmerged, dirty, uncertain (including
   unresolved attributable or uncertain stash or child-worktree WIP), held, or
   `--force` removals still require explicit operator approval.
4. **Report empty and conversation-only work separately.** Neither is
   automatically disposable. Ask for explicit operator permission before adding
   `--include-unused` or `--include-conversations`; the former does not
   authorize removal of conversation-only work.
5. **Verify the requested outcome, not just successful commands.** For a
   per-repository target, count actual remaining checkouts in each repository,
   including retained finalized and system checkouts. Preserve live owners and
   real unfinished work; backups, archive refs, hidden rows, and released claims
   are not checkout removal. Report retained owners and unsupported bookkeeping
   separately. The fleet guide covers producer containment and cohort-based
   reconciliation without weakening action-time safety checks.

**Recognized test venvs do not hold checkout disposal.** `cleanup` and
`finalize` delete untracked, Git-ignored `.test-venvs`/`.test-runs` roots that
hold only Python venvs, first, as part of removing the checkout. If a venv
cannot be removed, or the bounded inspection runs out of budget, disposal
waits with the Git root intact. A test root with reports or other content
holds the whole checkout for review. See
[cli-reference.md](../../docs/cli-reference.md#checkout-local-test-venvs).

**Resolve WIP; do not archive it as the outcome.** Commit and deliver useful
work; explicitly abandon superseded/rejected work only with operator approval
for the exact reset/discard. Recovery refs are not completion. Only selected
planning/prototype artifacts belong in a canonical effort with purpose, execution
owner and remaining gate retained. Completed-effort/history archival stays valid.
Follow [cleanup-details.md](references/cleanup-details.md) before destructive action.

**Never blanket-`--force` a batch of dirty worktrees.** `cleanup` refuses a
worktree with uncommitted changes *on purpose* -- that refusal protects real,
unlanded work. Treating "dirty" as a synonym for "safe to force" throws away
the one signal that distinguishes real work from noise, and one worktree's
noise doesn't prove the same of another's. **For every worktree reported
`dirty`, resolve it individually** -- read its actual diff (including staged
and untracked paths), land real work through the repo's own flow (PR or
direct, per `pr-profile`), or obtain exact operator approval to abandon obsolete/
rejected content. Discard confirmed noise only with the required approval,
file-by-file (never a bare `git clean -fd`). **Before actually discarding or force-clearing
anything, read [references/cleanup-details.md](references/cleanup-details.md)**
for the exact per-path discard commands (staged vs. untracked differ), the
fresh-safety-revalidation guarantees non-forced cleanup provides, and the
narrow, single-worktree `--force` exception -- the policy above tells you
*what* to do; that reference has the *exact commands* so you don't improvise
syntax.

**Investigating a whole backlog of worktrees stuck `active` with no clear
owner** (e.g. after a mux/daemon crash left status caches stale, or a
standing audit) is a different task from resolving one known-dirty
worktree -- read
[references/fleet-sweep.md](references/fleet-sweep.md) for the full
procedure: baseline health checks, releasing the claims-ledger backlog
first (mechanical and safe), and -- critically -- verifying each session's
actual *content* (directly for small sessions, via the `session-rampup`
sub-agent for large ones) before trusting a clean git tree and an empty
claims ledger to mean the work is done. Git-clean and claims-clear only
prove nothing was lost; they don't prove the story resolved.

## Worktree States

| Status | Meaning |
|--------|---------|
| `active` | In use -- live Copilot session detected |
| `wip` | Has uncommitted or unmerged work, no live session |
| `dirty` | Uncommitted changes in working tree |
| `unused` | No commits on branch, no live session |
| `pushed` | Changes pushed to the upstream default branch, awaiting finalization |
| `completed` | All content merged to default branch, safe to clean |
| `gone` | Worktree directory missing |
| `orphan` | No merge base with upstream |
| `finalized` | Merged to default branch, worktree removed |

## Cross-Worktree Safety

**CRITICAL: Never modify a sibling worktree with an active session.**
Read-only inspection (`git -C <path> log/status/rev-parse/merge-base`) is
always safe; **any mutating git operation on a sibling requires explicit
user authorization** -- ask first, even if the fix looks trivial, and
confirm which worktree and what operation before proceeding.

Worktrees with a live Copilot session always show as **active** regardless
of git state -- cleanup skips them and finalize defers destruction (this is
expected, not a failure). See [references/reference.md](references/reference.md)
§ Active Worktree Safety and § Session Detection for the full liveness-signal
model, titles, and diagnosing an unretired handoff predecessor pane (**never
manually kill a pane/process** to work around a suspected stuck handoff --
use `handoffs-check` instead).

## Resource Leases (atomic, cross-machine, same-harness)

The payload-local `lease` operation is the harness's one atomic primitive
for exclusive, cross-machine access to a scarce shared resource (a
CodeSpace, cross-repo worktree, container, bridge session):

```bash
agent-worktrees lease acquire <kind> <key> --holder <ref> [--ttl N]
agent-worktrees lease release <kind> <key> --token <oid>
agent-worktrees lease inspect <kind> <key>
```

See [references/leases.md](references/leases.md) for the full primitive
(fencing tokens, renew, the two-tier consumer model, degrade-safe behavior)
-- most agents only need `acquire`/`release`/`inspect`.

## Lifecycle

```
payload command / launcher
    │
    ▼
Arrow-key picker (always shown)
    ├─ Active worktrees → Resume (increment resume_count)
    ├─ New worktree → git worktree add + permission clone
    └─ Base repo → work directly in anchor (no isolation)
    │
    ▼
Copilot CLI session
    ├─ Copilot exits → session stays alive (supports /restart)
    ├─ Sign off → push-changes → finalize → exit shell
    └─ Detach → session preserved, rejoin later
```

## See Also

- [docs/entity-relationship-model.md](../../docs/entity-relationship-model.md) -- the suite-wide diagnostic playbook: given a session/worktree/task, which command resolves the rest (assigned worktree, sessions, bridge state, handoff chain)
- [references/pr-workflow.md](references/pr-workflow.md) -- full PR-mode reference
- [references/pr-attribution.md](references/pr-attribution.md) -- identifying a PR's source worktree from the marker (reviewer/maintainer perspective, not the author's)
- [references/obligations.md](references/obligations.md) -- finalize's outbound-resource obligation gate
- [references/cleanup-details.md](references/cleanup-details.md) -- per-worktree dirty resolution and cleanup safety guarantees
- [references/anchor-recovery.md](references/anchor-recovery.md) -- restoring a dirty, ahead, diverged or off-default anchor without losing work
- [references/fleet-sweep.md](references/fleet-sweep.md) -- investigating a fleet-wide backlog of stale/`active` worktrees (claims release + session-content verification)
- [references/leases.md](references/leases.md) -- the resource-lease primitive
- [references/reference.md](references/reference.md) -- payload-command resolution, cross-machine inspection, finalization merge mechanics, session detection, titles

## Plugin runbooks

On-demand setup, maintenance, recovery, and specialist runbooks in this plugin: [`agent-worktrees-related`](../../runbooks/agent-worktrees-related/RUNBOOK.md), [`agent-worktrees-repos`](../../runbooks/agent-worktrees-repos/RUNBOOK.md), [`agent-worktrees-wsl-provision`](../../runbooks/agent-worktrees-wsl-provision/RUNBOOK.md), [`cleaning-worktrees`](../../runbooks/cleaning-worktrees/RUNBOOK.md), [`create-setup-script`](../../runbooks/create-setup-script/RUNBOOK.md), [`finalizing-worktrees`](../../runbooks/finalizing-worktrees/RUNBOOK.md), [`git-collaboration`](../../runbooks/git-collaboration/RUNBOOK.md), [`resolving-state-home`](../../runbooks/resolving-state-home/RUNBOOK.md), [`service-lifecycle`](../../runbooks/service-lifecycle/RUNBOOK.md), [`setting-up-pr-identity`](../../runbooks/setting-up-pr-identity/RUNBOOK.md).
