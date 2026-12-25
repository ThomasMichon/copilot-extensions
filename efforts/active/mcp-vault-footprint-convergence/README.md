# MCP, Vault, and Footprint Convergence

- **Slug:** `mcp-vault-footprint-convergence`
- **Repo:** copilot-extensions
- **Branch(es):** Independent reviewed per-slice PRs targeting `dev`
- **Created:** 2026-12-16
- **Status:** Active
- **Vision:** [MCP Bridge (`agent-mcp`)](../../../visions/plugins/agent-mcp/README.md) ·
  [Vault Service](../../../visions/vault/README.md#footprint-registry-and-multi-repo-scope) ·
  [Machine State and Maintenance (`agent-machines`)](../../../visions/plugins/agent-machines/README.md) ·
  [User-State Carriers](../../../visions/user-state-carriers/README.md)
- **Umbrella issue:** #16619
- **Related issues:** #15886 · #15957 · #16008

## Goal

Update the standing visions and deliver the end-to-end implementation for
multi-repo Vault footprint discovery and scoping, owner-repo-tracked MCP
adapters with sanitized invoking-Copilot `PATH` propagation and machine-hoisted
default-vault resolution, and the `agent-machines` footprint/config-evolution
doctor plus carrier-backed per-machine mechanical maintenance queue.

## Guiding Intent

Eliminate the recurring friction where footprint switches, multi-repo
checkouts, and hoisted MCP bridges break credential lookup or lose repository
context. Every repository-originated MCP bridge retains its owning repository
context (duplicating adapters per repo when needed), machine-hoisted MCP
definitions resolve bare `agent-vault` to the machine's default vault,
`agent-mcp` propagates a sanitized `PATH` from the invoking Copilot launch to
itself and `agent-vault`, `agent-vault` reads the active footprint registry
with clean aggregate vs. single-entry scoping, and `agent-machines` provides a
report-first footprint/config doctor plus a write-once carrier maintenance
queue.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| `copilot-extensions` contributor | Vision alignment, effort stewardship, and independent per-slice implementation PRs | Isolated worktrees targeting `dev` |

## Coordination

- **Topology:** Independent, reviewed per-slice PRs targeting `dev`, each
  carrying targeted tests, static checks, and changefiles where plugins change.
- **Host (owns PRs):** Active implementation worktree per slice.
- **Delegates:** None; each slice completes and merges cleanly before or
  independently alongside sibling slices.
- **Handoff:** Update this effort's Plan, Validation Plan, and Journal as each
  PR merges until every plan and validation item is satisfied.

## Context

Recent vision updates (#16619 / PR #16621) established the `agent-machines`
footprint/config-evolution doctor, carrier-backed maintenance queue, and
multi-repo Vault scoping intent. Open issues #15886, #15957, and #16008 track
the registry-reader and repository-context gaps across `agent-vault` and
`agent-mcp`. This effort extends those visions with the three-point MCP+Vault
architecture and drives the concrete implementation slices through to merged
source and validation.

## Request

Public-safe summary of the operator directions (2026-12-16):

1. Align visions and steer the canonical effort for footprint/config-evolution
   doctoring, carrier-backed per-machine mechanical maintenance, multi-repo
   Vault footprint scoping, and the three-point MCP+Vault design:
   - Track owner repository per MCP declaration and allow duplicating MCP
     adapters per repository so repo-originated MCP bridges always maintain
     their repository context.
   - Allow machine-hoisted MCP definitions to invoke bare `agent-vault`
     commands resolving to the machine's configured default vault.
   - Propagate `PATH` from the invoking Copilot launch when launching
     `agent-mcp` (and thus `agent-vault`), filtering out relative entries,
     workspace/repository directories, and broadly writable directories.
2. Build out each implementation slice incrementally on `dev` with focused
   regression tests.

## Plan

### Phase 1 — Visions & Effort Steering
- [x] Author `visions/plugins/agent-mcp/README.md` and index it in `visions/README.md`.
- [x] Update `visions/vault/README.md` for configured machine default vault resolution on single-entry commands (including machine-hoisted bare `agent-vault`).
- [x] Create and index this active effort (`efforts/active/mcp-vault-footprint-convergence/README.md`).

### Phase 2 — `agent-vault` Footprint Registry, Multi-Repo Scoping & `<repo> vault` Pass-Through
- [ ] Update `agent-vault` `repo_discovery.py` to prefer the active footprint registry (`~/.copilot-extensions/registry/repos.yaml`, falling back to legacy `~/.agent-worktrees/repos.yaml`) and expose `discover_enabled_repos()`.
- [ ] Add `--project` (repeatable), `--vault`, and `--all-projects` scoping across aggregate (`cache-populate`, `cache-status`, `cache-inspect`, `cache-verify`, `which`, `diagnostics`) and single-entry commands, batching multi-repo sweeps per vault and resolving single-entry calls via explicit selector (`--project` / `--vault` / `--configuration-root`) -> CWD (for repository-scoped invocations) -> unique repo -> machine `default_vault` -> fail-closed (with repository-independent callers bypassing CWD so hoisted bridges never inherit a conflicting checkout's vault).
- [ ] Fix `agent-worktrees` `<repo> vault` pass-through so app-footprint `agent-vault` resolves cleanly without legacy-root breakage.

### Phase 3 — `agent-mcp` Owner-Repo Tracking, Per-Repo Duplication & Sanitized `PATH` Propagation
- [ ] Add `owner_repo` tracking on `BridgeConfig` and per-repo adapter keying/duplication across bridge resolution, `WarmPool`/`serve`, and materialization.
- [ ] Support bare `agent-vault` default-vault resolution for machine-hoisted MCP definitions (`owner_repo is None`) while binding repository context for repo-owned bridges.
- [ ] Implement sanitized `PATH` propagation (`path_env.py`) from invoking Copilot launches into `agent-mcp` (including `forward` -> `serve`) and its `auth.command` / `stdio` / `cli` child spawns, filtering out relative, workspace/repo, and broadly writable directories.

### Phase 4 — `agent-machines` Footprint Doctor & Carrier Maintenance Queue MVP
- [ ] Implement report-first footprint/config-evolution doctor (`FP-ENV-001`, `FP-REG-001`, `FP-SVC-001`, `FP-CACHE-001`, `FP-DOOR-001`, and harness-repo config checks) with `safe-auto` / `pr-codemod` / `operator-ceremony` classification.
- [ ] Implement carrier-backed per-machine maintenance queue (`queue` / `maintain`) with write-once SHA-256 manifest bundles, local lock + interrupted-outcome reconciliation, and write-once receipts.

## Validation Plan

- [ ] `tools/check-effort-vision-structure.py` and `tools/check-no-internal-identifiers.py` pass for Phase 1.
- [ ] Targeted `agent-vault` and `agent-worktrees` unit/CLI tests pass for footprint registry discovery, multi-repo aggregate sweeps, explicit-selector-over-CWD precedence, repository-independent default-vault vs. fail-closed single-entry scoping, and `<repo> vault` pass-through.
- [ ] Targeted `agent-mcp` unit/integration tests pass for `owner_repo` tracking, per-repo adapter duplication without collision, machine-hoisted bare `agent-vault` launched from a conflicting repo CWD, and sanitized `PATH` filtering across direct and resident `serve` paths.
- [ ] Targeted `agent-machines` unit/CLI tests pass for footprint/config doctor rules and maintenance queue integrity, serialization, interrupted-outcome reconciliation, and receipt creation.
- [ ] Static checks (`tools/typecheck.py --new-code`, `tools/check-module-size.py`, `tools/check-changefile-presence.py`, `tools/check-install-contract.py`) pass on every implementation PR.

## Journal

### 2026-12-16 — Kickoff & Phase 1 Vision Alignment
- Authored `visions/plugins/agent-mcp/README.md`, updated `visions/vault/README.md` and `visions/README.md`, and created this effort to steer Phases 2–4 cleanly across independent PRs to `dev`.
