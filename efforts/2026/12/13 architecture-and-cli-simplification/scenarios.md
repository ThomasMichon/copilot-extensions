# Scripted Orchestration Acceptance Drills

Parent effort: [`README.md`](README.md) (`#16260`)

These five reproducible workload scenarios define the end-to-end acceptance gate
for Phase 4 (`libs/cli-core`, `wt job`, and component CLI/IPC convergence). Each
drill exercises composable NDJSON pipelines, `--dry-run` safety, automatic
emergent-artifact tracking (`$CE_PARENT_CLAIM_REF`), and `<1s` KillSwitch revert
using isolated synthetic or mock-provider fixtures.

---

## Drill 1 — Cross-Host PR-to-Agent Ownership Join
- **Goal:** Given a repository slug (`owner/repo`), identify every open pull
  request and join it to its owning machine, worktree, head session, and live vs.
  dormant agent status in one pipeline without per-PR subprocess loops.
- **Prerequisites:** Mock PR provider fixture + 2 synthetic worktree claim
  ledgers (one active `agent-bridge` session, one dormant worktree).
- **Assertions:** Single `agent-pr list --repo <owner/repo> --format jsonl | agent-worktrees space join-prs --stdin --tracking-dir <ledgerA> --extra-tracking-dir <ledgerB> --format jsonl`
  pipeline emits exact structured rows in `<2s` with zero TUI launches or
  unattributed open PRs.

## Drill 2 — Remote Host Task Allocation & Live Feed Observation
- **Goal:** Enqueue a deduplicated task from a mini-charter on `stdin`, bind and
  allocate an isolated remote/local worker via `agent-bridge`, and stream its
  progress cursor.
- **Prerequisites:** Isolated `agent-dispatch` SQLite-WAL store + loopback/mock
  `agent-bridge` target.
- **Assertions:** Re-running `agent-dispatch task create --key <k>` is idempotent
  (`created: false` on replay); `agent-dispatch task bind --allocate` records the
  outbound claim on the caller when `CE_PARENT_CLAIM_REF` is set;
  `agent-bridge session feed` streams structured turn events cleanly.

## Drill 3 — Remote Host SSH Onboarding & Footprint Migration Preview
- **Goal:** Script the onboarding and footprint-migration preview sequence for a
  target host (`agent-ssh` profile emission & probe -> `worktree-manager footprint migrate --plan`
  read-only migration preview -> `agent-machines plan` baseline package preview).
- **Prerequisites:** Disposable container or mock SSH fixture with isolated
  `$HOME` / `$COPILOT_EXTENSIONS_DURABLE_HOME`.
- **Assertions:** `footprint migrate --plan` and `agent-machines plan` emit a
  complete ordered mutation plan with zero side effects; static `~/.ssh/config`
  remains usable when `agent-*` daemons are stopped.

## Drill 4 — Batch Worktree At-Rest Sweep & Dirty-Worktree Triage
- **Goal:** Partition older worktrees deterministically via
  `agent-worktrees space list --format jsonl | agent-worktrees space at-rest --stdin --format jsonl`,
  batch-finalize clean at-rest worktrees, and route dirty/unmerged worktrees to
  bounded mini-charter triage tasks without touching active sessions.
- **Prerequisites:** Synthetic repo with 4 worktrees (1 active session, 1 clean
  at-rest, 1 merged-PR needing sync, 1 dirty uncommitted).
- **Assertions:** Active session and dirty worktree are untouched by batch
  finalize; clean and synced worktrees finalize in one batch;
  `agent-worktrees job artifacts` lists every spawned triage task.

## Drill 5 — Instant GUID KillSwitch Revert & Break-Glass Anchor Recovery
- **Goal:** Prove `<1s` runtime behavior revert without installation rollback,
  plus unrestricted break-glass anchor `copilot` operation when hooks/daemons are
  paused.
- **Prerequisites:** Isolated `$COPILOT_EXTENSIONS_DURABLE_HOME` with a
  GUID-gated CLI path (`agent-worktrees job`) and simulated failing hook/daemon.
- **Assertions:** Tripping the GUID in `killswitches.yaml` (`killswitch-table.json`
  compatible, or `CE_KILLSWITCH`) restores the exact `else:` fallback on the next
  invocation; `CE_BREAKGLASS=1` allows anchor operations without daemon/hook
  lockouts; sacred `copilot`, `session-host`, and `sshd` PIDs are never signaled.
