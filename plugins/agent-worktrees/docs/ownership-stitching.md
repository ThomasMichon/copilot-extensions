# Ownership Stitching (`doctor --stitch-ownership`)

`agent-worktrees` models two worktree ownership classes:

- **session-bound** — a worktree with its own registered Copilot session(s) or
  resolved head session.
- **bare** — a sessionless checkout (a paired knowledge companion, child
  allocation, or headless delegate worktree). Every bare worktree should be
  owned by a session-bound worktree/session (`owner_ref` + consistent
  controller relation).

## Inspecting ownership gaps (report-only by default)

Ordinary `agent-worktrees doctor` computes a cheap, ledger-only summary of bare
worktrees missing `owner_ref`, self-referential `parent-session` controllers,
and duplicate occupied head sessions without reading transcripts.

For deep reconstruction from local Copilot session state, run the targeted
ownership-stitching pass:

```bash
agent-worktrees doctor --stitch-ownership [--worktree-id <id>] [--json]
```

The sweeper inspects local tracking records together with validated Copilot
`session-state` directories (`workspace.yaml`, `worktree-binding.json`,
`events.jsonl`, and rotated `events.<n>.jsonl` segments) under explicit
session, file, and byte caps (`--stitch-max-sessions`, `--stitch-max-bytes-mb`),
rejecting symlinks and reparse points.

## Applying corroborated repairs (`--fix`)

Add `--fix` only after reviewing the report:

```bash
agent-worktrees doctor --stitch-ownership --fix [--worktree-id <id>] [--json]
```

`--fix` is strictly fail-closed and applies only positively corroborated,
unambiguous repairs under per-record locks (retaining exact-bytes backups and
JSON audit logs under `<tracking-dir>/<worktree-id>/ownership-stitch-audit/`):

- **Reciprocal paired companions (`paired-missing-owner`)** — stitches
  `owner_ref` and an `owner-ref` controller when the paired harness record
  reciprocally declares `pair_role: harness` and points back to the companion.
- **`parent_session` resolution (`parent-session-missing-owner`)** — resolves a
  bare worktree's `parent_session` via `worktree-binding.json` /
  `workspace.yaml` to one unambiguous local session-bound worktree and upgrades
  the incomplete `parent-session` controller relation.
- **Self-referential controllers (`self-referential-parent-session`)** — ends a
  spurious `parent-session` controller referencing the worktree's own
  registered session via the controller lifecycle API without deleting history.
- **Corroborated transcript creation (`transcript-corroborated-owner`)** —
  stitches `owner_ref` only when a **complete** (uncapped, readable) sweep
  finds one unambiguous owning session-bound worktree with a correlated
  `tool.execution_start` / `tool.execution_complete` creation pair corroborated
  by `creation_nonce` or exact `branch` + `worktree_path`, and the invocation
  did not opt out with `--no-owner`, `--system`, or an explicit `--owner-ref`.
- **Duplicate occupied head sessions (`duplicate-occupied-head`)** — when
  workspace metadata positively proves which worktree owns the session,
  reconciles each foreign claimant through
  `session_cwd_guard.reconcile_foreign_session_registration`.

Path-activity mentions, audit/inspection reads, anchor-hosted parent sessions,
truncated scans, and competing candidate owners always remain report-only.

## Creation-time hardening

When `agent-worktrees create` runs without `--owner-ref`, `--no-owner`, or
`--system` from a neutral working directory outside any tracked worktree or
singleton anchor, `_resolve_owner_ref()` falls back to resolving the calling
session's owning local worktree from `COPILOT_AGENT_SESSION_ID` via
`worktree-binding.json` and `workspace.yaml` without overriding a CWD that
positively belongs to a distinct checkout.
