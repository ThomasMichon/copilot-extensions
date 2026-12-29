# Reconciling incomplete PR creation attempts

`pr-reconcile-creation` (and `agent-pull-requests reconcile-creation`) locally
retires either:

- a stale `creating`/`publishing` PR reservation whose transport outcome is
  unknown (`recovery_outcome: unknown`) and which has no prepared first-push
  fields or provider PR number; or
- an unnumbered, pushed-only `publishing` attempt (`recovery_outcome:
  pushed-only`) whose branch and exact commit were pushed before provider PR
  creation stopped without opening a PR; or
- an unnumbered `closed`/`cancelled` `publishing` attempt (`recovery_outcome:
  absent-head`) with intact first-push proof whose remote PR head branch is
  positively absent while both worktree `HEAD` and the recorded pushed
  commit(s) have independently landed on live upstream.

It requires explicit operator confirmation for that exact attempt and a concrete
reason. It never closes a provider PR, fabricates a merge, deletes the remote
branch, resets Git, or releases unrelated claims.

## Selected-runtime contract

`pr-status --all --no-live --json` declares
`creation_reconciliation_contract: agent-worktrees.pr-creation-reconciliation.v1`
and `creation_reconciliation_outcomes: ["unknown", "pushed-only", "absent-head"]`.
Older runtimes without `creation_reconciliation_contract` do not support local
creation reconciliation; older backends that declare the v1 contract without
`creation_reconciliation_outcomes` continue to support `"unknown"` and
`"pushed-only"` while refusing `"absent-head"`. Retiring an `absent-head`
attempt requires the caller to opt in with `--allow-absent-head`, preventing an
older frontend from committing an outcome it cannot validate.

Before any `absent-head` receipt is committed, rolling back either plugin is
safe because older backends omit `"absent-head"` from
`creation_reconciliation_outcomes` and newer backends refuse without
`--allow-absent-head`. Once an `absent-head` receipt is committed on an
unfinalized worktree, rolling `agent-worktrees` back to a prior version that
predates `absent-head` is **not supported while that worktree remains active**:
a rolled-back backend's `retired()` rejects idempotent replay of the persisted
receipt, and its older `heal_numberless_active_pr()` (which lacked the
`abandoned`/`retired()` exclusion) can copy a terminal sibling's PR number,
URL, and state onto the retired attempt during `reconcile`/`finalize`, which
also invalidates the receipt after re-upgrade. Finalize the worktree before
rolling back, or re-upgrade `agent-worktrees` before running `reconcile` or
`finalize` on a worktree holding an `absent-head` receipt.

## Eligibility and checks

Three shapes qualify under this contract:

1. **Ambiguous legacy reservation (`publication_outcome: unknown`):** an
   owner-bound v1 reservation in `phase: publishing` with no prepared
   first-push fields, no provider number/URL/head metadata, and matching
   worktree incarnation, where both local and remote PR-head refs are absent.
2. **Unnumbered pushed-only attempt (`publication_outcome: pushed-only`):** an
   owner-bound v1 `phase: publishing` attempt (`creating`/`open`) with
   cryptographically intact first-push fields (`push_head`, `push_source`,
   `push_base`, `push_binding`), no provider PR number, URL, or provider
   observation/attribution metadata, and matching repository/remote identity,
   where the remote PR branch still points at the exact recorded pushed commit.
3. **Closed/cancelled absent-head attempt (`publication_outcome: absent-head`):**
   an owner-bound v1 `phase: publishing` attempt in `state` `closed` or
   `cancelled` with cryptographically intact first-push fields, no provider PR
   number, URL, or provider observation/attribution metadata, and matching
   repository/remote identity, where the remote PR branch is positively absent,
   any local PR branch is absent or matches `push_head`, both worktree `HEAD`
   and `push_head` have landed on live upstream, and the caller explicitly
   passes `--allow-absent-head`.

Never-started `reserved` attempts continue to use `pr-abandon --creation` /
`agent-pull-requests cancel-creation`.

Before committing, the owner verifies under the existing publication authority
and per-worktree locks:

1. The owning worktree checkout is present, clean, and its `HEAD` content—plus,
   for pushed-only attempts, the recorded pushed commit(s)—has already
   independently landed on upstream (default branch or PR base).
2. The remote destination, repository slug, and provider endpoint match the
   original reservation. For legacy ambiguous reservations, local and remote
   PR-head refs must be absent; for pushed-only attempts, the remote PR branch
   must match the exact recorded pushed commit (and any local snapshot branch
   must match that commit) and is preserved untouched.
3. Live provider rediscovery confirms no untracked PR (in any state) exists for
   that head branch; already-tracked terminal (`merged`/`closed`) sibling PRs
   on the same worktree record are allowed only when every returned provider PR
   matches their tracked number and terminal state, and any open, untracked,
   or unavailable provider result refuses retirement.
4. Worktree `HEAD`, destination, remote tip (for pushed-only), ownership, and
   `pr_revision` are unchanged at commit time.

## Durable receipt and finalization

All original reservation and first-push fields (including `phase: publishing`,
`pr_id`, `branch`, `owner`, and `binding`) remain intact. Additive recovery
fields record `recovery_contract`, `recovery_outcome` (`unknown`, `pushed-only`,
or `absent-head`), `recovery_reason`, `recovery_actor`, `recovery_at`,
`recovery_revision`, `recovery_head`, and `recovery_upstream`. The entry
becomes terminal (`state: abandoned`) and increments `pr_revision`.

Ordinary and retained finalization recognize a retired receipt as **not
merged**, while still running all clean-tree, content-landing, live-PR, and
claim gates.

```text
# Preview eligibility without mutating the ledger (add --allow-absent-head for closed/cancelled absent-head attempts):
agent-worktrees pr-reconcile-creation <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --dry-run [--allow-absent-head] --json
agent-pull-requests reconcile-creation --worktree <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --dry-run --json

# Apply after explicit operator approval:
agent-worktrees pr-reconcile-creation <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --confirm [--allow-absent-head] --json
agent-pull-requests reconcile-creation --worktree <worktree-id> --creation <pr-id> --expected-revision <revision> --reason "<reason>" --confirm --json
```
