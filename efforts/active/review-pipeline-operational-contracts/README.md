---
visions:
  - visions/plugins/agent-bridge
  - visions/plugins/agent-dispatch
---

# Runtime Operational Contracts

- **Slug:** `review-pipeline-operational-contracts`
- **Repo:** copilot-extensions
- **Branch(es):** serial per-slice PRs against dev
- **Created:** 2026-10-12
- **Status:** Active
- **Vision:** Existing bridge lifecycle and dispatch authority/readiness intent
- **Umbrella issue:** [#6274](https://github.com/ThomasMichon/copilot-extensions/issues/6274)
- **Sub-issues:** [#6266](https://github.com/ThomasMichon/copilot-extensions/issues/6266)

## Guiding Intent

An installer must distinguish installing a runtime from activating its serving
generation. Operator readiness must reveal unavailable authority without
escalation or state effects. Windows process fixtures must enforce the actual
window, focus and ownership contract rather than hide a regression.

This closes existing lifecycle and authority intent. It does not introduce
consumer-specific review policy or a new background monitor.

## Participants

| Participant | Role | Reached via |
|-------------|------|-------------|
| Contracts coordinator | Own reviewed plan, integration and completion | This isolated worktree |
| Evidence reviewers | Bounded read-only source tracks and plan critique | Coordinator-mediated reports |
| Windows census repair | Correct proven process-attribution defects and preserve native failure evidence; exact hosted cause remains open | Public issue #6266, source `tidy-rotor` |

## Coordination

Serial reviewable slices preserve existing owner boundaries: bridge installers,
unified updater result propagation, dispatch authority and Windows status-monitor
process tests. Before edits, claim relevant issues and reconcile active overlap,
including #6266 and existing Windows launch efforts. No participant edits the
anchor, deployed payload, another participant's worktree or runtime state.
The Windows census participant owns only the existing status-monitor regression
fixture and its focused documentation. Activation/readiness implementation and
any production launch change retain their existing owners.

## Request

**Public-safe summary:** build an effort and necessary design changes, then
implement truthful activation results, safe explicit control-authority
readiness and the tracked Windows terminal-host regression. Consumer-specific
CLI/report policy is not part of this repository.

## Context

Source inspection found bridge installers can reach a completion summary after
cutover refusal/rollback. The unified updater already has installer exit-code
boundaries; success must not depend on stdout wording or installed-slot markers.

Before the readiness change, control-only calls refused absent or wrong
authority, but clients could not verify it without attempting an operation.
Ordinary worker credentials must not gain control privileges.

#6266 reports seven terminal-host descendants where the fixture permits one.
The production spawn already uses the shared windowless helper; source alone
does not distinguish an effective launch defect from an observation assumption.
Diagnose the actual boundary before changing it.

## Plan

The mechanism/test details below are **agent-recommended**, not an expansion of
the operator's requested outcomes. [Design contract](design.md) pins interfaces
and negative controls before implementation.

### Phase 0 - Reviewed proposal
- [x] Land this effort and contract through normal review before implementation
      (#6457).
- [ ] Reconcile relevant existing lifecycle/auth/process patterns and active
      issue ownership. Keep every publication self-contained and neutral.

### Phase 1 - Truthful serving activation
- [x] Preserve existing cutover result vocabulary and process exit boundaries;
      verify actual serving generation/version/readiness before completed rollout.
- [x] Report installed-but-not-activated as explicit partial/failure, including
      rollback; propagate it through the parent update result.
- [x] Preserve routine non-forcing cutover, active-turn ownership, generation
      fences and pre-commit rollback/post-commit forward semantics on both shells.

### Phase 2 - Read-only control readiness
- [x] Add explicit `agent-dispatch control-readiness` with bounded/redacted
      configuration source/presence and authenticated authority proof.
- [x] Add a dedicated read-only control-guarded probe rather than test by
      transition; preserve ordinary bearer and absent server-authority refusal.
- [x] No service-env discovery, automatic credential copying, configuration
      mutation, elevated fallback or auth material in output/argv.

### Phase 3 - Windows terminal-host boundary
- [x] Correct proven stale-parent PID attribution and retain native recurrence
      diagnostics (#7310); this does not resolve the historical hosted cause.
- [ ] Reproduce #6266 through the existing bounded runner and owned fixtures;
      compare effective launch flags/process identity with census assumptions.
- [ ] Fix only the proven cause while retaining visible-window/focus,
      single-hidden-tree and containment/lifetime assertions.
- [ ] Missing native prerequisites require a recorded Blocked state/evidence on
      #6266, not a weakened assertion, retry loop or completion claim.
      See the [retained capacity evidence](journal/history.md#2026-10-20---bounded-census-correction-merged-native-causality-retained).

### Phase 4 - Contract adoption
- [ ] Update owning patterns/architecture/skills and portable negative examples.
- [ ] Add mandatory changefiles, run bounded focused regressions and appropriate
      contract/install guards; audit final public artifacts and required checks.
- [ ] Land each implementation through review, prove release promotion, and
      record authorized rollout responsibility separately from merge.
- [ ] Resolve every Plan/Validation Plan item before effort completion/archive.

## Validation Plan

- [x] Reused root/intermediate parent controls fail before the census correction;
      conservative unavailable-identity, multiple-real-host and bounded native
      interpreter/console controls pass after it (#7310, 21 cases).
- [x] Both installer shells: busy/rollback/old serving version or failed
      readiness cannot report completed activation; successful cutover proves
      expected version/protocol and parent result propagation.
- [x] No routine force/cancel, stale installer promotion, or active-session
      interruption introduced by rollback or result handling.
- [x] Control readiness covers absent/wrong/worker credentials, missing server
      authority, command nonzero/empty/timeout and authorized direct/command
      sources, with no queue/config/generation/receipt effects or secrets.
- [ ] #6266 reproduction/fix preserves the exact native process-window-focus
      contract and cleans only owned descendants under bounded containment.
- [ ] Windows and POSIX focused tests, documentation-impact review, relevant
      install/contract guards and final provider reviews/checks pass.
- [ ] Public content contains no adopter-private identifiers, paths or rationale.
      Activation/rollout claims name verified evidence, not installed markers.

## Journal

- [2026-12-24 - Activation and control-readiness release evidence](journal/2026-12-24-released-contracts.md):
  Phase 1 and 2 source and focused validation are complete. Runtime adoption
  and the Windows terminal-host qualification remain open.
- [2026-10-12 to 2026-10-20 - Proposal, prerequisites, and Windows census](journal/history.md).

## See Also

- [Design contract](design.md)
- [Graceful cutover pattern](../../../docs/patterns/graceful-daemon-cutover.md)
- [Windows launch pattern](../../../docs/patterns/windows-background-process-launch.md)
