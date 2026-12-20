# Reconciling ambiguous legacy PR creation attempts

`pr-reconcile-creation` (and `agent-pull-requests reconcile-creation`) locally
retires a stale `creating`/`publishing` PR reservation whose transport outcome
is unknown and which has no prepared first-push fields or provider PR number.

It requires explicit operator confirmation for that exact attempt and a concrete
reason. It never closes a provider PR, fabricates a merge, resets Git, or
releases unrelated claims.

## Selected-runtime contract

`pr-status --all --no-live --json` declares
`creation_reconciliation_contract: agent-worktrees.pr-creation-reconciliation.v1`.
Older runtimes without this field do not support local creation reconciliation.

## Eligibility and checks

Only an owner-bound v1 reservation in `phase: publishing` with no prepared
first-push fields, no provider number/URL/head metadata, and matching worktree
incarnation qualifies. Never-started `reserved` attempts continue to use
`pr-abandon --creation` / `agent-pull-requests cancel-creation`.

Before committing, the owner verifies under the existing publication authority
and per-worktree locks:

1. The owning worktree checkout is present, clean, and its `HEAD` content has
   already landed on upstream (default branch or PR base).
2. Both local and remote PR-head refs are absent, and the remote destination and
   provider endpoint match the original reservation.
3. Live provider rediscovery confirms no untracked PR (in any state) exists for
   that head branch; already-tracked terminal (`merged`/`closed`) sibling PRs
   on the same worktree record are allowed only when every returned provider PR
   matches their tracked number and terminal state, and any open or untracked
   PR refuses retirement.
4. Worktree `HEAD`, destination, ownership, and `pr_revision` are unchanged at
   commit time.

## Durable receipt and finalization

All original reservation fields (including `phase: publishing`, `pr_id`,
`branch`, `owner`, and `binding`) remain intact. Additive recovery fields record
`recovery_contract`, `recovery_outcome: unknown`, `recovery_reason`,
`recovery_actor`, `recovery_at`, `recovery_revision`, `recovery_head`, and
`recovery_upstream`. The entry becomes terminal (`state: abandoned`) and
increments `pr_revision`.

Ordinary finalization recognizes a retired receipt as **not merged**, while
still running all clean-tree, content-landing, live-PR, and claim gates.

```text
# Preview eligibility without mutating the ledger:
agent-worktrees pr-reconcile-creation <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --dry-run --json
agent-pull-requests reconcile-creation --worktree <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --dry-run --json

# Apply after explicit operator approval:
agent-worktrees pr-reconcile-creation <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --confirm --json
agent-pull-requests reconcile-creation --worktree <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --confirm --json
```
