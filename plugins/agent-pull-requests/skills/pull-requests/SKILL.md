---
name: pull-requests
description: >
  Author-side and cross-repo pull-request workflow using `agent-pull-requests`
  (and `<repo> pull-requests <verb>`). Use whenever creating, updating, pushing,
  checking, waiting on, reviewing, or merging pull requests across GitHub,
  Gitea, and Azure DevOps — replaces the deprecated `agent-worktrees` PR verbs.
  Trigger phrases include:
  - 'create PR'
  - 'open a pull request'
  - 'update PR'
  - 'push PR'
  - 'pr status'
  - 'pr checks'
  - 'wait for PR'
  - 'merge PR'
  - 'pr ready'
  - 'pr nudge'
  - 'pr complete'
  - 'agent-pull-requests'
  - 'pull-requests'
---

# Pull Requests (`agent-pull-requests`)

> **Canonical author-side PR surface.** Use `agent-pull-requests <verb>` (or
> `<repo> pull-requests <verb>` through a project binstub) for every PR
> operation. Legacy `agent-worktrees` PR verbs (`create-pr`, `pr-status`,
> `pr-watch`, `pr-merge`, `pr-ready`, `pr-nudge`, `pr-complete`, `pr-diff`,
> `pr-comment`, `pr-review`, `pr-abandon`, `pr-research`, `set-pr`, and
> PR-mode `push-changes`) remain available as deprecated compatibility aliases
> and emit a stderr notice.

Invoke `agent-pull-requests` directly on `PATH` (`~/.local/bin`, with
`.local/bin/agent-pull-requests` in the session folder available when `PATH`
was not inherited). Worktrees remains the single owner of repository bindings,
account resolution, worktree tracking, and PR claims. For live provider
research and local worktree reconciliation, select the Worktrees peer
explicitly. In the examples, `<path-to-agent-worktrees>` means the trusted
launcher path (`command -v agent-worktrees` in Bash or
`(Get-Command agent-worktrees.ps1).Source` in PowerShell). Standalone
`agent-pull-requests subscriptions resolve-config --json` reports local
configuration, **not** live branch protection or permission.

## Two Addressing Modes

1. **Inside a tracked worktree (zero boilerplate):** omit `--repo` and
   `--number` — `agent-pull-requests` resolves the current worktree's tracked
   PR and configured provider automatically (GitHub, Gitea, or Azure DevOps).
   From outside a project, `<repo> pull-requests <verb>` (or `-p <repo>`)
   threads the registered project name while preserving the caller's working
   directory for relative `--body-file` paths.
2. **Checkout-free cross-repo (`--repo <owner/repo>`):** address any registered
   target repository directly from your claimant worktree (or via
   `--claimant-dir <abs-path>`) without creating a local checkout of the target.

Never fall back to raw `gh pr create` / `az repos pr` / `git push` to bypass
the configured provider binding, attribution, tracking, or claim obligations.

## Core Author Workflow

```bash
# 1. From the source worktree root, check the tracked branch and target policy
agent-pull-requests --help     # also: agent-pull-requests <verb> --help
agent-worktrees get pr-profile   # direct | pr-human-merge | pr-agent-merge | pr-self-merge
agent-pull-requests research --worktrees-command <path-to-agent-worktrees> --json

# 2. Open a PR from the current worktree (squashes, pushes head, opens & records PR)
agent-pull-requests create --title "Concise PR title" --body-file <path> --json
# (or: <repo> pull-requests create --title "..." --body-file <path> --json)

# 3. Capture the baseline, then check for work already pending (see below)
agent-pull-requests cursor
agent-pull-requests status --threads --json
# If waiting, run in a background shell that wakes this session on exit
agent-pull-requests wait --since <cursor> --until any --timeout <seconds> --json

# 4. Peek at live state or check status anytime (one-shot, non-blocking)
agent-pull-requests status --json
agent-pull-requests checks --json

# 5. Address review feedback: commit, then push (and optionally update title/body)
agent-pull-requests push --json
agent-pull-requests update --push --title "..." --body-file <path> --json

# 6. Merge according to the repo's profile
agent-pull-requests merge --json        # pr-agent-merge: signals merge consent / auto-complete
agent-pull-requests merge --now --json  # pr-self-merge: direct merge once review + required CI pass

# 7. Reconcile the worktree after merge, then finalize when the objective is done
agent-pull-requests complete --worktrees-command <path-to-agent-worktrees> --json
agent-worktrees finalize --json
```

## Keep the next action covered

**Do the work that is ready now.** Authors own the same PR through review,
CI, real conflicts, replies, re-review, consent where applicable and verified
merge. A push, approval or merge request is not landing. Respect holds and
human gates. If closed unmerged, preserve the work and report the disposition;
don't mark the change delivered.

**Assigned reviewers** verify the candidate, post and confirm the verdict
within their charter. Retain findings for replies and revisions. Never edit
the author's branch, supply their consent or infer merge authority from review.
A round-bound reviewer returns its result to the supervising owner as directed;
that owner keeps follow-up coverage through landing or accepted transfer.
Revisit changed evidence, not an identical verdict on a timer.

1. Use the consuming repository's review window in seconds. For each PR,
   use the same target, provider and perspective for `cursor`,
   `status` and `wait`. Use the last handled event's **opaque cursor**. If
   none exists, capture one **before** reading live state, then handle anything
   already actionable. Don't take a new baseline after a push and assume
   nothing happened in between. A terminal result needs no new watch.
2. Confirm the wait is running with a completion notification or consume its
   immediate result. Cover the next relevant events, including closure.
   A status snapshot, subscriber ID alone or detached process without a
   return route cannot wake you. Don't race an existing supervisor.
3. On wake, reconcile the live head, threads, checks, holds and merge state
   before acting. Re-arm after each nonterminal result, including a finite
   timeout, within the owner's limits. On failed or uncertain registration,
   reconcile before retrying; use bounded recovery or escalate with the PR,
   cursor, owner and next action. Never silently drop coverage. Transfer
   pending events and verify successor coverage before retiring owned watches.

**Switching to a durable callback?** `watch subscribe` cannot take your
saved cursor. Its first observation can absorb an intervening approval as
the baseline. Keep the notifying cursor wait covering the gap until the
same owner verifies the callback baseline and reconciles live state again.
If baseline readiness cannot be established, stay with the cursor wait.
Use an authorized, idempotent wake consumer, acknowledged delivery, a finite
`--timeout` and explicit supported `--until` events. Defaults cover merge
and closure, not feedback, and have no deadline. Reconcile duplicate events
before acting; registration alone is not proof of delivery.

## Command Reference

| Verb | Purpose |
|------|---------|
| `create` | Open a PR from the current worktree (`--title`, `--body`/`--body-file`, `--draft`, `--new`, `--no-open`, `--dry-run`) or cross-repo (`--repo`, `--head`, `--base`, `--key`) |
| `push` | Push local feedback/rebase commits to the active worktree's open PR branch (`--title`, `--dry-run`) |
| `update` | Update PR title/body metadata (and push commits in one call with `--push`) |
| `status` | One-shot live PR state, verdict, reviewer roster, revision lineage, mergeability, checks, and effective flow profile (`--all`, `--no-live`, `--threads`, `--resolve-threads`, `--format table\|json\|jsonl`) |
| `checks` | List CI check runs, commit statuses, and Azure DevOps branch-policy evaluations (`--format table\|json\|jsonl`) |
| `list` | List PRs in a target repository (`--repo`, `--state`, `--limit`, `--format`) |
| `wait` | Block until PR review/CI/conflict/merge transitions occur (`--until`, `--since`, `--interval`, `--timeout`) |
| `cursor` | Capture a race-proof baseline cursor for `wait --since` |
| `merge` | Signal merge consent (`pr-agent-merge`) or merge directly with `--now` (`pr-self-merge`) |
| `ready` | Move a draft PR to ready-for-review (does not grant merge consent) |
| `nudge` | Request an automated reviewer re-review (e.g., bound bot reviewer) |
| `complete` | Reconcile the worktree onto upstream after its PR merges (distinct from `agent-worktrees finalize`) |
| `diff` | Read the PR's unified diff (supports repeatable `--path <file>` filtering and `--format table\|json\|jsonl`; synthesizes bounded unified diffs with exact merge-base metadata on Azure DevOps) |
| `file` | Read a bounded repository file at a PR revision (`--path`, `--ref head\|base\|target\|<40-char-sha>`, `--start-line`, `--end-line`, `--max-bytes`) |
| `bundle` | Fetch PR `status`, `checks`, `threads`, and `diff` concurrently in one process with one resolved token (`--path`, `--no-checks`, `--no-threads`, `--no-diff`, `--json`) |
| `threads` | Read review discussion threads, top-level PR comments, and review summaries (`--format table\|json\|jsonl`) |
| `comment` | Post a general comment, inline review comment (`--path`, `--line`, `[--end-line]`, `[--side RIGHT\|LEFT]`), or thread reply (`--thread <id>`), with validating `--dry-run` and `--expected-head` |
| `review` | Submit a review verdict (`--approve` / `--request-changes` / `--comment`, plus Azure DevOps native `--approve-with-suggestions` / `--wait-for-author` / `--reject` / `--reset-vote`, `--body` / `--body-file`, batch `--comments-file`, and validating `--dry-run`) |
| `resolve-thread` / `reopen-thread` | Resolve (ADO `--status fixed\|closed\|wontfix\|bydesign`) or reopen a review discussion thread, with validating `--dry-run` |
| `abandon` | Two-step confirmed closure of a superseded PR (`--reason`, `--confirm`) or unpublished creation cancellation |
| `set` | Record PR metadata (`--url`, `--number`, `--state`, `--branch`) on a worktree |
| `research` | Inspect live provider settings where supported; requires `--worktrees-command` |
| `bar` / `rounds` | Evaluate merge-bar clauses or review-round convergence |
| `associations` | Read tracked PRs and claimed cross-repo PR obligations for a worktree |
| `attribution` | Parse, sweep, or decode source-attribution markers (`parse` / `sweep` / `decode`) |
| `watch` | Non-blocking subscriptions against the shared watch daemon (`subscribe` / `unsubscribe` / `status` / `health`) |

## Flow Profiles & Merge Rules

- **`pr-human-merge`:** open and iterate with `create`/`wait`/`push`/`status`; a human approves and merges (`merge` does not apply).
- **`pr-agent-merge`:** after live-head approval, run `agent-pull-requests merge` to apply the repo's consent marker / auto-complete; re-arm `wait` until `merged`.
- **`pr-self-merge`:** once the configured review and every required check pass with no unresolved threads or change requests, run `agent-pull-requests merge --now --json`. On agent-reviewed repos, agents are the Maintainers — never wait for or escalate to a human reviewer (even on external Contributor PRs, an independent Maintainer agent fulfills the required approval with neutral AI disclosure, which is not self-approval when another contributor authored the PR). Evaluate the target's required checks (such as `maintainer-approval`) and open Medium/High findings rather than GitHub's `reviewDecision` alone or non-required `UNSTABLE` checks: an automated reviewer's advisory `Needs a closer look` / "human review is needed" overview prose with zero open Medium/High findings is not a human-review gate.
- Always check `status --json` / `wait` payloads rather than assuming a repo's profile; follow any refusal's stated process.

## Migration from Deprecated `agent-worktrees` PR Verbs

| Deprecated `agent-worktrees` command | Canonical `agent-pull-requests` command |
|--------------------------------------|-----------------------------------------|
| `agent-worktrees create-pr` / `pr-create` | `agent-pull-requests create` (or `<repo> pull-requests create`) |
| `agent-worktrees push-changes` *(PR mode)* | `agent-pull-requests push` (or `update --push`) |
| `agent-worktrees pr-status` | `agent-pull-requests status` |
| `agent-worktrees pr-watch wait ...` | `agent-pull-requests wait` *(pass `--repo <owner/repo> --number <n>`, not positional args; `watch` is only for daemon `subscribe`/`unsubscribe`/`status`/`health`)* |
| `agent-worktrees pr-watch cursor ...` | `agent-pull-requests cursor` |
| `agent-worktrees pr-merge` | `agent-pull-requests merge` |
| `agent-worktrees pr-ready` | `agent-pull-requests ready` |
| `agent-worktrees pr-nudge` | `agent-pull-requests nudge` |
| `agent-worktrees pr-complete` | `agent-pull-requests complete` |
| `agent-worktrees pr-diff` / `pr-comment` / `pr-review` | `agent-pull-requests diff` / `comment` / `review` |
| `agent-worktrees pr-abandon` / `pr-research` / `set-pr` | `agent-pull-requests abandon` / `research` / `set` |
| `agent-worktrees pr bar` / `pr rounds` | `agent-pull-requests bar` / `rounds` |

Worktree lifecycle (`create`, `list`, `status`, `finalize`, `cleanup`, `gc`,
`claims`, `repos`, `related`, and direct-push `push-changes`) stays on
`agent-worktrees` — see the `worktree` skill. For full flag details, see
[docs/cli-reference.md](../../docs/cli-reference.md) and
[docs/author-operations.md](../../docs/author-operations.md).
