# Session quota only

## Goal

> Exposing the user's actual monthly quota programmatically back to Copilot is still useful, but that can be a quick extension, and not a whole pile of other things. The rest of this is mostly just info that can go stale. Let's keep the tool and focus on sunsetting everything else.

- **Slug:** `session-quota-only`
- **Repo:** copilot-extensions
- **Branch(es):** reviewed slices into `dev`
- **Created:** 2026-12-18
- **Status:** Done
- **Completed:** 2026-12-18
- **Vision:** [On-demand monthly quota](../../../../visions/harness-guidance/README.md#on-demand-monthly-quota)
- **Umbrella issue:** #16810

## Guiding Intent

Prefer the current user's own session reading to a separate accounting system.
No stale advice or quota checks in the path of unrelated work.

## Participants

| Participant | Role | Reached via |
|---|---|---|
| Contributor | Extension, packaging and validation | #16810 |

## Coordination

One owner drives dependent PRs through review. Preserve public compatibility
notes, evidence and remaining obligations in the issue and journal.
For `budget-guidance`, this direction supersedes the conflicting product
requirements in [budget-aware model routing](../../../active/budget-aware-model-routing/README.md).
It does not close that effort or change independent routing gates.

## Context

The existing SDK extension registers `budget_guidance_session_quota`
without a startup read. The separate runtime has a CLI, adapters, a launch
writer and install/upgrade support. Several shared tests use it as an
example runtime. Context auditing already belongs to `customizing-copilot`.

## Request

1. Retain the small, session-owned quota tool and make the provider's
   actual monthly data useful without a CLI or post-processing service.
2. Sunset the rest of the budget plugin. Preserve the plugin ID and user
   choices. No live cleanup, account changes or new data collection.

## Plan

### Quota tool
- [x] Reconcile the predecessor plan and validation with its owner: retire
  adapter, projection, pacing, CLI and launch-cue obligations; transfer
  session attribution, units, raw reset, freshness, absence semantics and
  packaged extension qualification here. Preserve prior evidence, native
  deferrals, rollout limits and unrelated work.
- [x] Preserve session checks and explicit selectors. Expose unambiguous
  monthly data or an honest unavailable result; no pacing or inference.
- [x] Remove startup budget publication and stale guidance. Preserve
  unrelated writers, rule discovery and the context audit owner.

### Runtime sunset
- [x] Remove Python runtime, configuration, setup, advisory and installer
  surfaces from the active payload. Reconcile release and test consumers.
- [x] Document upgrade behavior and remaining historical compatibility.
- [x] Check upgrade from the Python-bearing plugin separately from a fresh
  extension install. Preserve current selections, sessions, user state and
  pending operations; never infer old-runtime cleanup from tool readiness.

## Validation Plan

- [x] Verify actual entry registration and monthly/legacy, unavailable,
  ambiguous, malformed, expired and identity-change cases with a fake SDK.
- [x] Verify no budget startup writer, no active CLI or runtime dependency,
  and source and packaged extension discovery. Retain coverage of other
  products and supported predecessor transitions.
- [x] Check package, documentation and release contracts; complete review
  and record results. No live quota call or claim of deployment.

## Proposal

Keep the existing session RPC and bounded allowlist. Use the selected
provider's own fields. No new permission, polling or global account lookup.
Leave already-installed generations, user files and pending operations to
their lifecycle owners. Removing a catalog entry point is not an uninstall.

## Journal

- [2026-12-18: Inventory](journal/2026/12.18%20inventory.md)
- [2026-12-18: Payload and compatibility](journal/2026/12.18%20payload.md)
- 2026-12-18: #16815 merged into `dev` at `0318c8a537`. Review fixes
  covered malformed default evidence, fractional balances and the smaller
  installer portfolio. The strict type ratchet and all required checks
  passed. The unchanged machine-gate fixture drift is tracked in #16816.
  This closes source delivery, not promotion or live-session verification.
