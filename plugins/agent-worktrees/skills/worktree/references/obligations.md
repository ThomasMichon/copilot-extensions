# Worktree — Finalize's Outbound Resource Obligations

Full itemized procedure for resolving each obligation kind that blocks
`finalize`'s obligation gate (`AGENT_WORKTREES_OBLIGATION_GATE=block` by
default). The entrypoint's rule stands: resolve, never bypass, never
force-release a claim.

- **A cross-repo worktree you created** -- finalize *it* first; its finalize
  flips this worktree's claim to `at-rest` automatically (no manual step).
- **Your paired knowledge worktree** -- its reciprocal pairing carries a
  protected `worktree` claim. Land its real changes through its own publication
  policy and finalize that sibling before the harness. Clean/unused is not
  finalized. Generic settle, release/remove, sweep, overwrite, handoff and
  `--abandon` cannot clear the claim while the exact reciprocal sibling is not
  finalized; unavailable or mismatched sibling state holds responsibility.
  Harness finalization restores missing legacy pair claims instead of silently
  concluding with unfinished knowledge work.
- **A borrowed CodeSpace/container** -- merge or move its work off-box, then
  disconnect (the disconnect hook stamps it `at-rest` **and mirrors that onto the
  shared lease**, so the settle is visible cross-machine), or run
  `<agent-codespaces catalog argv[0]> finalize <name>`.
- **A bridge session** -- drive its worktree to final.
- **A tracked pull request** -- ordinary PR reconciliation releases its claim
  after the configured provider confirms it merged or closed, including a
  previously cached terminal record with a lingering claim. A closed PR stays
  closed, not merged: its unmerged branch content and any child worktree still
  need their own safe closeout. Provider failure or unknown state retains the
  claim. Closing or abandoning an unmerged PR still requires operator direction.
  A provider-confirmed reopen restores its active PR claim; source-head
  containment alone does not settle an open provider resource.
- **A crashed/gone holder that never settled** --
  `<agent-worktrees catalog argv[0]> claims sweep`
  (dry-run) then `--apply` explicitly reclaims provably-gone-and-safe
  obligations. Finalize never auto-reclaims creator ownership. A stale *codespace*
  obligation -- including one owned on a different machine -- is reclaimed by
  reading the disposition mirror off the shared lease, so a clean disconnect
  anywhere unblocks it.
- **Genuinely cannot close the children yourself** -- ownership still stays with
  the creating agent. Do **not** choose a handoff unilaterally: ask the operator.
  Only after the operator explicitly names another recipient/flow may you run
  `<agent-worktrees catalog argv[0]> finalize --abandon --handoff-to <recipient-or-flow>`.
  `--abandon` without `--handoff-to` is refused. The command re-homes the
  obligations to a durable orphanage with that recipient recorded; it never
  drops them. **Creating-agent cleanup is the default; affirmative handoff is the
  only exception.** The creating agent remains responsible until the named flow
  accepts the transfer. Immediately:
  1. save the finalizing worktree id printed in the orphan entries;
  2. run `<agent-worktrees catalog argv[0]> claims cleanup --worktree-id <source-worktree-id>` as a dry-run;
  3. investigate each selected resource (child git/PR state, CodeSpace work,
     active sessions), then finalize/settle it through its owning lifecycle;
  4. use `<agent-worktrees catalog argv[0]> claims cleanup --worktree-id <source-worktree-id> --apply` only for
     the selected resources you intend to reclaim, and rerun the selective
     dry-run until it reports no matches.

  Never run unfiltered `claims cleanup --apply` merely to clear your blocker:
  with no selector it acts on the **entire orphanage**, including unrelated
  agents' resources. Do not report the parent fully closed while its selected
  orphan entries remain; if the named recipient cannot accept them, return to
  the operator rather than inventing a different flow.

Inspect the ledger any time with
`<agent-worktrees catalog argv[0]> claims show`, or move named obligations to a
consumer worktree with
`<agent-worktrees catalog argv[0]> claims handoff offer ...` followed by the
consumer's affirmative
`<agent-worktrees catalog argv[0]> claims handoff accept <bundle-id>`. For a
consumer on another machine, `accept` does **not** invent a new bridge RPC: it
holds the shared claim-handoff lease as a fence, SSHes to the **source
machine's own project binstub** for the source-side settle, then commits the
consumer-side ledger locally. Creator
ownership is invariant: `AGENT_WORKTREES_OBLIGATION_GATE=warn|off` does not
permit releasing unsettled resources without the affirmative handoff above.

> **Investigating someone else's already-open PR or worktree, not your own
> obligations?** The `owner_ref` recorded above is walkable in reverse: given
> a worktree id (in any coordinated project),
> `claims show --worktree-id <id> --json` returns its full ledger, including
> the creator's `.owner_ref` **and** the `.outbound` resource inventory.
> `claimant-liveness <owner_ref> --json` reports whether that creator is still
> live. Projecting only `.owner_ref` does not inspect outbound custody.
> See the **`tracing-claimant-graphs`**
> skill for the full walk (including chaining multiple hops back to a root).

For quick PR-to-worktree/controller navigation, use ordinary `pr-status` or
the explicit [repository PR sweep](../../../docs/pr-sweep.md). Their recorded
ownership evidence is not a liveness verdict or permission to settle a claim.

Use the explicit form only when the executing `claims --help` advertises
`--worktree-id`; the older-runtime read is `claims <id> --json`. The
[CLI compatibility contract](../../../docs/cli-reference.md#provider-first-compatibility-and-rollback)
defines that deprecated upgrade/rollback window; neither form grants cleanup.

## Resources you create out-of-band aren't auto-journaled -- claim them by hand

Auto-journaling only covers resources created through the blessed paths: a
worktree via `<agent-worktrees catalog argv[0]> create`/bridge dispatch, and a
CodeSpace via `<agent-codespaces catalog argv[0]> ssh`. Anything you bring into being **another way** is invisible
to the finalize gate unless you journal it yourself — so `finalize` would let this
worktree vanish while that work is still open. Journal it as a claim on **this**
worktree, and settle it when it's done:

```
# You opened a cross-repo / ADO PR out-of-band (e.g. an example-web PR created with
# the AZ CLI / ADO REST / gh, NOT the payload-local create-pr operation):
aw='<agent-worktrees catalog argv[0]>'
"$aw" claims add pr <pr-url-or-id> --owner-ref "$("$aw" get owner-ref)"
# ...later, when that PR merges or closes:
"$aw" claims settle <pr-url-or-id>     # or: claims release <pr-url-or-id> --remove
```

The gate is **kind-agnostic** — a `pr` (or `codespace`/`container`/`workdir`)
claim blocks finalize exactly like a worktree claim, so this keeps you honest
about unfinished cross-repo work. But the reclaim **sweep spares `pr`-kind
claims** (it can't prove an arbitrary PR safe), so a `pr` claim is **manual to
settle** — there is no auto-reclaim. Kinds: `worktree|codespace|container|ssh|
workdir|pr|derived` (see *Derived output directories* below).

## Cancelled task-backed handoffs

Cancellation does not make `task` claims invisible to this gate. A recorded
creator binding selects the exact project, worktree and record/claim incarnation;
the Dispatch owner must independently confirm terminal state before guarded
settlement. A candidate, producer/reservation fence, replacement or unavailable
owner retains the claim. Legacy tasks without a binding require an explicitly
owner-qualified retry, never caller-CWD or leaf-ID guessing.
See [creator-claim closeout](../../../../context-handoff/docs/creator-claim-closeout.md)
for the native binding/pin contract and separate partial outcomes.

## Derived output directories -- `derived` claims

A producer that creates a regenerable directory inside this worktree's checkout
(a test venv, a build or type-check cache) records it as an open **`derived`**
claim instead of leaving untracked bulk behind. The claim blocks `finalize`
like any other obligation; **nothing deletes a derived directory implicitly** --
finalize never removes it and `claims sweep` always skips the kind. The owner
settles each path explicitly, one at a time:

```
aw='<agent-worktrees catalog argv[0]>'
"$aw" claims add derived <path> --creator <tool>   # creates <path> + marker, opens the claim
"$aw" claims settle <path> --reclaim --dry-run     # report the checks, change nothing
"$aw" claims settle <path> --reclaim               # delete exactly <path>, then settle the claim
"$aw" claims release <path>                        # keep <path>, drop the claim
```

`claims add derived` creates the directory and writes a `.derived-claim.json`
marker into it (worktree id, a random nonce also stored in the claim's note,
creator tool, creation time). A path that **already exists** without a marker
matching this worktree's ledger entry is **refused**: a producer never adopts a
directory it did not create. Re-adding a path this worktree already claimed
re-proves the marker and keeps its nonce. Python producers inside the plugin can
call `agent_worktrees.derived_claims.claim_directory(path, creator=...)`, which
runs the same transaction in-process and raises `DerivedClaimError` on refusal;
everything else uses the CLI command above.

`settle --reclaim` deletes only that one ledger entry's directory, and only
when every check passes: the marker names this worktree and the ledger entry's
nonce; the path is strictly inside this worktree's checkout (lexically and
after resolving links, never inside `.git`); nothing at or below it is a
symlink, junction or other reparse point (never followed); no link sits
between the checkout and it; Git tracks no file beneath it; the ledger would
accept the settle (no handoff reservation, owner not finalizing); and no live
process uses it. "No live process" fails closed: on POSIX every live process
owned by this user must be fully inspectable, and on Windows the directory is
first moved aside, which Windows refuses while any process works in it or
holds a file inside it open. Any failure refuses, leaves the claim
open and lists every reason. It never acts on another worktree's claims, and
there is no bulk form. Overwriting the claim's note (`claims annotate`) drops
the nonce, after which reclaim safely refuses -- release the claim instead.
`finalize --abandon --handoff-to ...` releases derived claims like any other
kind and keeps their directories.
