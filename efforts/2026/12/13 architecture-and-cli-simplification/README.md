# Architecture, Vision, and CLI-Surface Simplification

## Goal

Realign `copilot-extensions` around crisp, non-contradictory visions and standing invariants; restore `PATH`-first execution with Two-Tier Subsystem + GUID KillSwitch revertibility; triage accreted efforts/issues; and simplify the >1,050 flat CLI subcommands and multi-daemon locks into clean `[DATA]` / `[PROC]` / `[TTY]` noun-verb hierarchies with `--dry-run`, NDJSON streaming, and scriptable outer-loop orchestration—while preserving `~/.copilot-extensions/` start-fresh-then-recover footprints and never stranding live agents.

- **Slug:** `architecture-and-cli-simplification`
- **Repo:** copilot-extensions
- **Branch(es):** serial, independently revertible PRs targeting `dev`
- **Created:** 2026-12-12
- **Status:** Done
- **Vision:** `visions/README.md`, `visions/agent-fabric/README.md`, `visions/plugin-services/README.md`, `visions/installer/README.md`
- **Umbrella issue:** [#16260](https://github.com/ThomasMichon/copilot-extensions/issues/16260)

## Guiding Intent

Pay down conservative patch-on-patch accretion across visions, skills, hooks, and CLIs without breaking active users or ongoing `~/.copilot-extensions/` footprint work (`#7028`). Every behavioral step ships behind a revertible KillSwitch GUID (`~/.copilot-extensions/killswitches.yaml`) with explicit transitional shims (`docs/COMPATIBILITY.md`) so the toolkit can always return to a known-good state in `<1s`.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Architecture driver | Meta-skills, invariants, KillSwitches, `PATH`-first flip, corpus triage, and `cli-core` rollout | Managed `copilot-extensions` worktrees against `dev` |

## Coordination

- **Topology:** Independent, review-gated PRs targeting `dev`.
- **Host (owns PRs):** Architecture driver (`#16260`).
- **Known-Good Baseline:** `origin/dev` `af4d09d3bc09669b7c3cf8cadefa7bbfef082c26`, `origin/main` `fc204f0a34a081cc83e700562601765b3df50c2e`.

## Context

A full repository census measured 71 components (1.27M non-test LOC), 459 guard/fence/receipt modules (191k LOC), 67 vision READMEs (25.3k lines), >1,050 CLI subcommands (`<3%` `--dry-run`), and 168 active efforts. Standing boundaries live in `docs/INVARIANTS.md`; active transitional bridges vs. retired paradigms (`installation-cells`, plugin self-provisioning, `live-sessions`, `effort-agendas` DB, `mention-guard.mjs`) live in `docs/COMPATIBILITY.md`. Aligns with `source-managed-runtime-installs` (`#7028`) and `reconstructible-runtime-state` (`#7947`).

## Request

1. Audit visions and exposed CLI/hook/extension/daemon surfaces; separate core invariants (`docs/INVARIANTS.md`) and transitional compatibility (`docs/COMPATIBILITY.md`) from pure should-be visions.
2. Reform `visions`, `efforts`, and `REVIEW.md` so visions replace superseded modes in place (`<=200 lines`), efforts stay lean goal-pinned maps (`<=150 lines`, retiring `effort-agendas`), and *Backport -> Prune -> Blind Re-Derive* replaces patch-on-patch accretion.
3. Ship unified Subsystem + GUID-table KillSwitches (`~/.copilot-extensions/killswitches.yaml`) and Break-Glass survivability (sacred `copilot`/`session-host`/`sshd` processes, anchor `copilot`, GCM, static SSH).
4. Restore `PATH`-first agent guidance + real-time `MIGRATION_MAP` CLI re-learning so live agents keep working across local updates without losing tools/services.
5. Triage open efforts and issues against the non-stale visions.
6. Deliver shared `libs/cli-core` (`[DATA]`/`[PROC]`/`[TTY]` planes, consequentiality tiers, `--dry-run`, `--format jsonl`, `--stdin` batching, `[TTY]` agent guard, `wt job` artifact tracking) and converge component CLIs/daemons, validated by scripted orchestration drills.

## Plan

### Phase 1 — Invariants, Compatibility, Meta-Skills & Vision Reset (Request 1, 2)
- [x] Publish `docs/INVARIANTS.md` and `docs/COMPATIBILITY.md`; supersede retired leaf visions (`installation-cells`, `process-telemetry`, `process-registry`, `status-monitor-singleton`).
- [x] Update `envisioning`, `backporting-visions`, `planning-efforts`, `completion-gate.mdc`, and `REVIEW.md` to enforce replace-in-place visions, lean goal-bound efforts, and CLI/guard discipline.
- [x] Rewrite oversized core visions (`plugin-services`, `installer`, `agent-fabric`, `agent-worktrees`, `agent-bridge`, `agent-dispatch`, `agent-pull-requests`, `agent-remote-driver`, `agent-index`, `agent-logger`, `agent-ssh`, `agent-containers`, `agent-codespaces`, `context-handoff`, `efforts`) to `<=200 lines` each.

### Phase 2 — Unified KillSwitches & `PATH`-First Continuity (Request 3, 4)
- [x] Land `libs/killswitch` (`#16266`: `~/.copilot-extensions/killswitches.yaml`, `CE_KILLSWITCH`, `CE_BREAKGLASS`, GUID table + registry, and `killswitch` CLI).
- [x] Flip `sessionStart` guidance back to `PATH`-first (retiring static per-plugin `session-command-catalog` files while keeping `.local/bin` forwarders and active slots for finite PIDs) and wire `MIGRATION_MAP` + `[CLI-RELEARN]` envelopes.

### Phase 3 — Open Effort & Issue Corpus Triage (Request 5)
- [x] Batch-archive initial wave of completed and retired-paradigm efforts (`#16277`: 17 efforts; `#16323`: 3 efforts), preserving `#7028`/`#7947`.

### Phase 4 — `libs/cli-core`, `wt job` & Component Convergence (Request 6)
- [x] Land `libs/cli-core` (`#16296`: `[DATA]`/`[PROC]`/`[TTY]` planes, `[READ]`/`[SAFE]`/`[MUTATE]`/`[DESTRUCTIVE]` tiers, `--dry-run`, `--stdin` NDJSON, `[TTY]` agent refusal) and `wt job` (`#16328`: `$CE_JOB_ID` / `$CE_PARENT_CLAIM_REF` artifact capture + `space` NDJSON pipelines + 5 Scenario Drills; static `PATH`-first skill/agent sweep `#16307`).
- [x] Converge component CLIs and SQLite-WAL local IPC in GUID-gated waves (`agent-remote-driver` + `agent-worktrees` `#16328` -> `agent-pull-requests` `#16338` -> `agent-dispatch` + `agent-bridge` `#16340` -> `agent-vault`/`agent-mcp`/`agent-logger`/`agent-index`/`budget-guidance` `#16350` -> `agent-codespaces` + `agent-containers` `#16349` -> `agent-ssh` + `agent-machines` + `services/chat` `#16351`), qualified against the 5 orchestration drills in [`scenarios.md`](scenarios.md).

## Validation Plan

- [x] `tools/check-skills.py`, `tools/check-plugin-rules.py`, `tools/check-effort-vision-structure.py`, `tools/check-docs-consistency.py`, and `tools/check-promotion-release-scope.py` pass with zero errors.
- [x] `tools/run-tests efforts` passes cleanly after meta-skill updates.
- [x] Every runtime phase proves `<1s` GUID KillSwitch revert to prior behavior and passes the 5 scripted orchestration drills defined in [`scenarios.md`](scenarios.md) without stranding live sessions (`#16262`–`#16351` all promoted to `main` via `validate-and-promote.yml` through `#16358` / `9878fbd3273e`, run `49223959376`; live `killswitch` GUID revert measured at `1.02 ms` and `test_orchestration_scenario_drills.py` `5/5` passed across Windows and Linux multi-host updates).

## Journal

### 2026-12-14 — Full Suite Promoted to `main` (`#16358`), Live `<1s` KillSwitch & 5 Scenario Drills Qualified, Effort Archived
- Confirmed `Validate and promote dev to main` (`49223959376`) promoted the complete Phase 1–4 suite (`#16262`–`#16351`, all 19 registered KillSwitch GUIDs) onto `main` as `9878fbd3273e` ([`#16358`](https://github.com/ThomasMichon/copilot-extensions/pull/16358)). Verified installed multi-host updates on Windows and Linux without stranding live sessions, measured live GUID KillSwitch revert at `1.02 ms` (`<1s` target) with `[CLI-RELEARN]` palette forwarding, and confirmed all 5 scripted orchestration drills (`test_orchestration_scenario_drills.py`) pass (`5/5`); archiving effort and closing `#16260`.

### 2026-12-14 — Waves 4D (`#16340`), 4F2 (`#16350`), 4F1 (`#16349`), & 4E (`#16351`) Complete Suite-Wide CLI Convergence
- Merged [`#16340`](https://github.com/ThomasMichon/copilot-extensions/pull/16340) (`agent-dispatch` + `agent-bridge`, promoted in `49208007429`), [`#16350`](https://github.com/ThomasMichon/copilot-extensions/pull/16350) (`agent-vault`, `agent-mcp`, `agent-logger`, `agent-index`, `budget-guidance`), and [`#16349`](https://github.com/ThomasMichon/copilot-extensions/pull/16349) (`agent-codespaces` + `agent-containers`), and completed Wave 4E [`#16351`](https://github.com/ThomasMichon/copilot-extensions/pull/16351) (`agent-ssh`, `agent-machines`, `services/chat`), registering all 19 revertible KillSwitch GUIDs in `schemas/killswitch-registry.json`.

### 2026-12-13 — Wave 4C `#16338` Merged & `#16295` Promoted (`49153662455`); Wave 4D (`agent-dispatch` + `agent-bridge`)
- Merged Wave 4C [`#16338`](https://github.com/ThomasMichon/copilot-extensions/pull/16338) (`agent-pull-requests` `[DATA]`/`[PROC]` convergence) and confirmed `Validate and promote dev to main` (`49153662455`) promoted [`#16295`](https://github.com/ThomasMichon/copilot-extensions/pull/16295) cleanly onto `main`. Converging `agent-dispatch` (`3f7a1c84-5e29-4b10-9d63-8a4e2f7c1b50`) and `agent-bridge` (`6c2e94b1-8d37-4f52-a190-3e7b5c8d2a14`) onto `libs/cli-core` with `--format {table,json,jsonl}`, `--dry-run` plans, OS-locked SQLite-WAL `--key` idempotency, `task <verb>` / `session <verb>` noun-verb routing (`task bind --allocate` and `session feed` for Drill 2), `MIGRATION_MAP` `[CLI-RELEARN]` forwarding, and `$CE_JOB_ID` emergent artifact capture.

### 2026-12-13 — Waves 3C (`#16323`), 4A1 (`#16296`), 4B (`#16307`), & 4A2 (`#16328`) Merged & Promoted; Wave 4C (`agent-pull-requests`)
- Merged [`#16307`](https://github.com/ThomasMichon/copilot-extensions/pull/16307) (`PATH`-first static placeholders across 829 references), [`#16323`](https://github.com/ThomasMichon/copilot-extensions/pull/16323) (3 completed efforts archived), [`#16296`](https://github.com/ThomasMichon/copilot-extensions/pull/16296) (`libs/cli-core`), and [`#16328`](https://github.com/ThomasMichon/copilot-extensions/pull/16328) (`agent-worktrees job` + `space` NDJSON pipelines + all 5 Scenario Drills, promoted to `main` in run `49146143604`). Converging `agent-pull-requests` (`8d4c62f9-1b73-4e85-9a24-7c0f5e3b6190`) onto `libs/cli-core` with `list`/`checks`/`status --format jsonl`, `--dry-run`, SQLite-WAL `--key` idempotency, outbound `@mention` sanitization, `MIGRATION_MAP` `[CLI-RELEARN]`, and `$CE_JOB_ID` emergent-PR capture.

### 2026-12-12 — Phase 2 (`#16266` + Wave 2B `PATH`-First & `MIGRATION_MAP`) & Wave 3A (`#16277`)
- Merged [`#16266`](https://github.com/ThomasMichon/copilot-extensions/pull/16266) (`libs/killswitch` + GUID Picker guard) and [`#16277`](https://github.com/ThomasMichon/copilot-extensions/pull/16277) (archived 17 completed/superseded efforts); delivered GUID-gated `PATH`-first `sessionStart` guidance (`9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47`), `MIGRATION_MAP` real-time CLI forwarding + `[CLI-RELEARN]` envelopes (`7b3d91e4-6a12-4c88-9f05-2e4a8c1d7b63`), and `agent-worktrees` interactive TUI guard (`fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411`).

### 2026-12-12 — Phase 1B Core Vision Rewrites
- Rewrote 15 oversized core and plugin visions (`plugin-services`, `installer`, `agent-fabric`, `agent-worktrees`, `agent-bridge`, `agent-dispatch`, `agent-codespaces`, `agent-index`, `agent-ssh`, `agent-logger`, `agent-containers`, `context-handoff`, `efforts`, `agent-pull-requests`, `agent-remote-driver`) to `40–108` lines each (`-12,296` net lines), preserving all child-vision links and inbound `#anchor` contracts (`vault` and `agent-chat` were already `<=200` lines).

### 2026-12-12 — Kickoff & Phase 1A Foundation
- Audited all 67 visions, 71 components, and >1,050 CLI subcommands; opened umbrella `#16260` and merged Phase 1A foundation (`#16262`: `docs/INVARIANTS.md`, `docs/COMPATIBILITY.md`, meta-skills, `REVIEW.md`, and initial leaf supersessions).
