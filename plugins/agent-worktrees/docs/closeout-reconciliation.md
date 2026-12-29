# Closeout Reconciliation (`doctor --reconcile-closeout`)

`agent-worktrees doctor --reconcile-closeout` inspects finalized and at-rest
local worktrees for residual local closeout blockers without forcing cleanup or
clearing live obligations:

```bash
# Report-only preview (default):
agent-worktrees doctor --reconcile-closeout [--closeout-worktree <id>] [--json]

# Apply verified settlements under per-record locks:
agent-worktrees doctor --reconcile-closeout --fix [--closeout-worktree <id>] [--json]
```

## Verified settlement classes

Every mutation retains an exact-bytes YAML backup and appends a structured JSON
audit entry under `<tracking-dir>/<worktree-id>/closeout-reconcile-audit/`.

1. **Alias-equivalent finalized self-session claims (`finalized-self-session-claims`):**
   Groups live `session` self-claims on `finalized` records by `session_id` and
   releases the group atomically only when every machine key is a proven local
   alias for this execution space, no claim in the group is opaque,
   producer-owned, or reserved in a handoff bundle, strict liveness probes prove
   inactivity, and the session is positively concluded/handed-off, lease-expired,
   or has a verified absent directory under the readable local `session-state`
   root. Unregistered hostnames and active processes always veto release.
2. **Cached terminal PR claims (`cached-terminal-pr-claims`):**
   Reuses `terminal_claim_reconcile.release_cached_terminal_pr_claims` for
   provider-confirmed terminal PRs only.
3. **Settled local child `worktree:` claims (`settled-child-worktree-claim`):**
   Under deterministic dual-record locks, settles an outbound local worktree
   claim only when the target child record is positively verified `finalized` or
   `archived`, clean on disk, free of open follow-ups, pending handoffs,
   unsettled non-session claims, and non-terminal PRs, and strictly inactive.
4. **Terminal local controller relations (`terminal-controller-relation`):**
   Under deterministic dual-record locks, ends an active worktree controller
   relation via `end_controller_relation` (preserving history) when the
   controller worktree is positively verified `finalized` or `archived`, free of
   pending handoffs and active outbound claims back to the child, and inactive.

## Target-verified cross-machine locality (`prune`)

`prune.cross_machine_claim_count` verifies local target existence and positive
machine-alias equivalence before counting a legacy-hostname worktree claim as
cross-machine, preventing local paired companions created before a machine
rename from being misclassified as remote (`XM1`).
