# Worktree — Cleanup Details

Full mechanics behind the entrypoint's cleanup rules: fresh safety
revalidation, and the per-worktree dirty-resolution procedure.

## Fresh safety revalidation before removal

Paired harness/knowledge checkouts require the
[joint cleanup operation](../../../docs/worktree-lifecycle.md#remove-a-pair-in-one-admitted-cleanup-pass).
The independent reapers below retain either member. Both records must be
finalized, both native cleanup admissions must pass, and the harness must be
provably non-executing in that same lock-held pass. No force option bypasses
this relationship.

The three **non-forced** cleanup reapers all re-check safety from fresh state
at the action moment, not just at scan time: batch
`cleanup --clean`, single-item `cleanup --worktree-id <id>`, and the automatic
finished-session sweep each reacquire `FinalizeLock`, reload the tracking
record, rebuild worktree-local liveness, re-classify git state, re-derive
conversation turns, and re-run the complete cleanup disposition immediately
before the reap. For a missing worktree directory, the branch-merged proof is
also re-run under that same lock, except for a verified retired checkout
(below). Non-forced cleanup then keeps the
per-record `_RecordLock(require_sidecar=True)` held through `_reap_worktree`,
so the tool's own record writers (claim/follow-up/session-registration
mutations) cannot slip a conflicting change into the final read→delete window.

### Verified retired checkouts: ledger-only retirement

A record left at a former worktree root (the project's `worktree_root` was
relocated) is admitted as a **verified retired checkout** only when it is a
local record of this machine, its path basename equals its worktree ID, nothing
exists at the path (`lstat` reports it absent; any other error refuses), the
path is outside every registered project's anchor and current root, and no
registered anchor's git worktree inventory still lists it (prune a stale entry
first). Symlinks, plain directories and paths inside another live namespace are
refused.

Cleanup of an admitted record retires **only its ledger**: the branch is never
deleted, so no branch-merged proof is needed, and nothing at the path is
removed. The admission is taken once under the record lock; a checkout or link
that appears at the path afterwards is a replacement, so the reap defers
(bucket `retirement-deferred`) instead of deleting it, even with `--force`. A
refused tombstone write, an unreadable path, or a paired member that joint
cleanup does not admit also defers and keeps the ledger. Paired members other
than a harness anchor keep the branch check and the joint cleanup path.

Automatic callers targeting one unused workspace use
`cleanup --worktree-id <id> --automatic --include-unused`. This mode requires an
exact ID and rejects `--force`. The owner checks the freshly loaded dispatch
provenance under the same record lock before removal: an allocated pending or
retrying dispatch workspace is preserved even with no claimant, no turns and
clean content. Opaque dispatch provenance is preserved too. Only owner
conclusion hands a dispatch workspace to the existing managed-GC route;
automatic single-item cleanup does not replace that lifecycle.

Explicit operator single-item cleanup without `--automatic` retains its
existing semantics, including the separately documented force escape hatch.
Callers must not retry an unsupported automatic mode as ordinary cleanup.

This is a **fail-closed, in-tool writer fence**, not a universal filesystem
lock: arbitrary external edits or raw git commands outside agent-worktrees can
still race the local delete. `cleanup --worktree-id <id> --force` remains the
documented, narrower exception: it still refreshes liveness under `FinalizeLock`
and refuses an active/hosted session, an open or unconfirmed PR, and held
outbound resource obligations. It deliberately bypasses dirty/WIP,
inbound-claimant, follow-up and branch-merge checks, not responsibility for
unfinished PRs or owned children.

Ordinary Git-ignored checkout content (bytecode caches, build output and similar
regenerable artifacts) does not block cleanup and is deleted with the checkout.
Explicitly preserved homes remain protected, including with `--force`, whether or
not Git ignores them: a checkout-local `.effort-agenda` is held until its owner
rescues or retires it. This includes legacy local history; an export alone does
not establish a supported writer cutover or permit source deletion. Producers
that keep durable data under another ignored checkout-local path must move it
outside the checkout before retirement. Failed index inspection is a hold, not
an empty result.
Nonempty tracked submodule paths are held too: the parent's clean status does
not inspect their ignored evidence. Have the submodule owner preserve or dispose
of its local data and deinitialize it through Git before retrying root cleanup.
List/status eligibility remains advisory and uses no fresh Git scan;
the physical removal boundary always rechecks.

Before physical removal, cleanup also checks for live processes whose current
directory is inside the checkout. Any observed holder defers removal, including
with `--force`: the checkout, branch, trust and tracking record stay intact.
Finalize can mark landed work finalized while retaining its checkout and branch
for the same reason. Neither path kills mux sessions or cwd-matched processes.
A matching cwd shows use, not teardown ownership; let the process owner stop it,
then retry ordinary cleanup.
Unavailable inspection also defers removal; the current cwd reader supports
Windows and Linux, not macOS. A deferred single-item cleanup reports
`removed: false`, `skipped: true` and its reason in JSON and text, rather than
claiming the checkout was removed.
If the checkout was removed but later branch cleanup fails, the result instead
reports `removed: true`, `skipped: false`, `ok: false` and retains the warning;
text output shows the removal and warning rather than claiming a deferral.
Strict retirement inspection resolves the checkout root and observed cwd paths
before matching, so symlinked ancestors do not hide a live holder.
The retirement guard also includes the inspecting process itself, even though
the legacy general-purpose process enumerator excludes its caller.
Strict enumeration must contain the inspecting PID; an empty/unmounted `/proc`
or an empty Windows census is unavailable evidence, not an empty holder set.
Retaining a checkout does not waive finality checks: PR finalization rechecks
landed content after holder inspection before marking either a retained or a
removed checkout finalized.

Open PRs override `finalized` tracking and Git-completed content. The same
obligation check runs before retiring a missing checkout and before archiving
its tracking record. A stale open PR remains a hold until `--reconcile-prs`
confirms its terminal state; held claims require ordinary settlement or an
explicit accepted transfer. Neither a missing directory nor `--force` releases
that responsibility.

For an explicitly finalized, inactive worktree held only by its own `at-rest`
session claim after a missed session-end release, use the existing lifecycle
operation: `conclude-session --worktree-id <id> --session-id <session> --state
concluded`. It rechecks inactive liveness and releases only that exact settled
self-session claim under the record lock. It does not fabricate a native end
event, release active claims or alter another session's claim. Unknown or live
liveness refuses recovery. Then retry ordinary non-forced cleanup; every other
source, PR, ownership and cleanup gate remains in force. Generic
`claims reconcile-at-rest` continues to exclude session claims.

Usually no recovery is needed: session self-claims are activity leases. Once
the session's own session-state activity is older than the lease (30 minutes
for an `at-rest` claim on a finalized worktree, 2 hours for an `active`
claim), sweeps treat the claim as gone and the idle pane no longer keeps the
finalized worktree ACTIVE. Continued conversation after finalize does not
reopen it; only new uncommitted/untracked changes, commits past the
finalized HEAD, a new downstream claim or a follow-up do.

**Known limitation:** a record whose tracking `status` is already
`finalized` can still mask genuinely new WIP or conversation-only content added
*after* finalize, because `_apply_tracking_override` currently collapses that
fresh state to `COMPLETED` before `cleanup_disposition` sees it. Records with
a finalize checkout stamp are no longer masked once HEAD has moved past the
stamped head while still ahead of the base; legacy unstamped records keep the
conservative masking, and the tests pin both behaviors.

## Dirty worktrees: resolve per-worktree, never blanket `--force`

`cleanup` (and `remove-system`) refuse a worktree with uncommitted changes
**on purpose** — that refusal is the tool protecting real, unlanded work.
`cleanup --worktree-id <id> --force` (and `remove-system ... --force`) exist
for a genuine, individually-verified exception, not as a bulk shortcut for a
backlog of `dirty` worktrees. Treating "dirty" as a synonym for "safe to
force" throws away the one signal that distinguishes real work from noise —
and a mode-only or superseded diff in worktree #1 doesn't guarantee the
same is true of worktree #2 through #23.

For **every** worktree `cleanup` reports as `dirty`, go in individually:

1. **Read the actual diff, including staged and untracked paths.** `DIRTY`
   covers modified, staged, *and* untracked content — `git diff` alone only
   shows unstaged tracked changes. Run `git status --porcelain` first to see
   every path, then `git diff HEAD` for the full tracked diff (staged +
   unstaged), and open each untracked file directly. Distinguish a real
   change (content not already on the default branch, an unlanded fix) from
   noise (a stray mode-only flip, a scratch file, a local edit later
   superseded upstream) — don't rely on `--stat`, which renders a mode-only/
   rename-only change as `0 insertions/deletions`, indistinguishable at a
   glance from real content.
2. **Commit and deliver useful work through the repo's contribution flow — branch on
   `pr-profile`.** Check `<agent-worktrees catalog argv[0]> get pr-profile`
   first: a `pr-*` profile means commit, open its PR, get it
   reviewed/merged (see § PR Workflow in SKILL.md); a **`direct`** profile has no
   PR flow at all — commit and let `finalize` land the work directly (see
   § Two-Phase Sign-Off in SKILL.md). Sending a direct-profile repo through PR
   steps just produces inapplicable instructions. If the diff looks like it
   duplicates something already on the default branch, confirm with
   `git diff <default-branch> -- <path>` before writing it off as noise —
   don't assume. If the work is superseded or no longer aligned with the
   current objective/vision, use the explicit abandonment procedure below
   instead of committing obsolete content or archiving it as the outcome.
   Selected planning/prototype material may become a named artifact of its
   canonical effort only when its purpose, execution owner and remaining
   acceptance are explicit; useful source work must not disappear into that
   exception. An archive or recovery ref alone is not reconciliation.
3. **With the required operator approval, discard confirmed noise file by file, matching how it's
   dirty.** `git checkout -- <path>` only restores the working tree from
   the index — a **staged** noise change stays staged and the path stays
   dirty. For a tracked path, discard both index and working tree with
   `git restore --staged --worktree -- <path>` (or `git checkout HEAD --
   <path>`, equivalent for this purpose). For **untracked** noise, remove
   only the reviewed path(s) — `git clean -fd -- <path>` (or plain `rm`) —
   never a bare `git clean -fd`, which deletes every untracked file and
   directory in the worktree, including unrelated unreviewed work.
4. **Re-check state before assuming plain `cleanup --clean` will prune it.**
   A clean tree does not by itself make a worktree `completed` — it
   reclassifies to whatever the underlying content actually is: `wip` if it
   still carries unmerged commits ahead of the default branch (not pruned
   by plain `cleanup --clean`; resolve that content by delivery or explicitly
   approved abandonment); `unused` if it now has no commits *and* the session held no
   conversation turns (needs `--include-unused`); or `conversation-only` if
   it has no commits but the session *did* hold turns (needs the separate
   `--include-conversations` flag — `--include-unused` alone does **not**
   cover this bucket). Confirm with the user per the existing "ask before
   purging unused" rule in either case — clearing noise doesn't
   retroactively make a worktree's conversation/planning history
   disposable. Only a worktree that reclassifies to `completed`/`gone` is
   pruned by plain `cleanup --clean` with no extra flag. If `cleanup` still
   skips a worktree you expected to be clear, that reclassification — not
   `--force` — is the next thing to check.

If a whole batch of worktrees turns out `dirty` for the **same root
cause** (e.g. a shared tool stamping every worktree with an identical
mode-only bit or a stale generated file), that is itself a defect worth
tracking or fixing at the source — reaping the symptom once, by hand, after
verifying it's genuinely inert, is reasonable; silently normalizing
`--force` as the standing remedy for that pattern is not.

### Abandon superseded or rejected WIP only with exact approval

The normal outcomes are useful work committed and delivered, or an explicit
operator-approved abandonment of the particular obsolete/rejected work.
Archiving WIP is not a third completion outcome. This does not prohibit
archiving genuinely completed efforts or retaining historical lifecycle records.

1. **Establish the disposition.** Compare all authored commits and staged,
   unstaged, untracked and relevant ignored content with current source and the
   canonical objective/vision. Record concrete delivery/supersession evidence
   or the operator's explicit rejection. Age, branch-ahead counts, a clean
   checkout or a missing owner do not establish that work is obsolete.
   Resolve or explicitly retain/transfer every remaining objective, PR and
   resource obligation; abandoning one patch does not complete its parent.
2. **Request exact destructive consent.** Name the checkout, actual branch and
   HEAD, the index/working content to discard, any untracked/ignored paths
   affected, the pinned published reset target if applicable, and any expected
   lifecycle claim settlement. State what recovery will remain, or explicitly
   disclose unrecoverable loss when none will be retained. Approval of a
   cleanup preference, artifact export or another checkout is not this grant.
3. **Revalidate before effects.** Confirm the actual repository/branch/content,
   live and protected owners, PRs, claims and remaining responsibility after
   the approval pause. Verify required recovery independently, including both
   index and raw working variants, not just HEAD or a filtered patch. A backup
   is recovery storage, never the requested outcome. Changed or unavailable
   evidence stops the action; do not displace another owner or repair metadata
   merely to make the candidate eligible.
4. **Perform only the approved discard/reset.** Use the per-path commands above
   when that is the approved scope. Only an explicit whole-checkout grant may
   authorize `git reset --hard <approved-published-tip>` on the exact branch.
   It moves that branch and overwrites index/working content, and may remove
   untracked paths obstructing tracked files; disclose those effects before
   approval. It does not generally remove other untracked/ignored files.
   Never add a blanket `git clean`, switch to a different branch, or apply the
   grant to other checkouts.
5. **Use the ordinary lifecycle, then verify the result.** Recheck all remaining
   source states and obtain a fresh positive native landing explanation before
   normal `finalize` and exact non-forced cleanup. A clean reset is not proof
   that the original objective landed. Record the approved abandonment
   truthfully; retain remaining responsibility with its named owner. Verify
   the actual checkout/registration/branch outcome and any retained recovery.
   A refusal or unexpected effect is a stop, not permission for `--force`,
   manual finalization, claim release or history rewriting.

### Reconcile repeated noise without discarding real work

For suspected CRLF-only changes, prove byte equality after **only** the intended
line-ending normalization, separately for the index and working tree against
their Git blobs. A whitespace-ignoring diff, file count, or one representative
checkout is not that proof. Review untracked files separately. With the
required discard authorization, restore only the proven noise paths, then
recheck staged and unstaged state; preserve any other difference.

For committed or locally modified work that appears superseded, fetch the
current default/PR bases and inspect the actual code hunks and provider state.
Squash merges can preserve the change without preserving commit ancestry.
Likewise, an old patch export whose only differences are path headers is not
automatically a distinct fix. Record which current content or merged PR covers
the intent; an open PR from another author is not permission to replace it.
Do not blindly reapply an old implementation merely because its commit is not
an ancestor of the default branch.

Give each unique remaining change a disposition: already landed/superseded,
still needed with an accountable driver, or an explicit rejection/retention
decision. A backup branch or archive is recovery storage, not reconciliation.
Unsupported causal claims in old documentation or session conclusions need
fresh evidence or an owner decision, not publication to make cleanup pass.
