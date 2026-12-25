# Bridge Inventory Freshness

## Goal

Correct freshness/completeness reporting for `agent-bridge` fleet and source
listings. For every reachable machine, report whether the authoritative view
is complete within each source's own freshness budget. Report unreachable
hosts separately. Deliver freshness and liveness updates over the existing
live event stream without polling SSH hosts.

- **Slug:** `bridge-inventory-freshness`
- **Repo:** copilot-extensions
- **Branch(es):** Independent source PRs to `dev`, in slice order
- **Created:** 2026-12-17
- **Status:** Active
- **Vision:** [Unified session addressing](../../../visions/plugins/agent-bridge/README.md#unified-session-addressing--delivery) and [version-skew-safe contracts](../../../docs/patterns/service-contract-evolution.md)
- **Umbrella issue:** #16765

## Guiding Intent

Distinguish a known, complete but expired observation from an incomplete
observation and from an unreachable host. Neither advisory discovery nor a
carrier failure should obscure what the reachable inventory actually proves.
This closes a reporting gap in [Unified Bridge Inventory and Lifecycle](../unified-bridge-inventory-and-lifecycle/README.md)
without changing that effort's custody, lifecycle or rollout gates.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Reporting author | Owns the reporting and feed slices, verification and source PRs | #16765 |
| Existing Bridge and Worktrees owners | Retain transport, discovery and roster custody | #13811, #16678 and #16760 |

## Coordination

- **Topology:** Review this plan before implementing; merge advisory/fleet
  reporting before starting subscription implementation.
- **Host (owns PRs):** Reporting author.
- **Delegates:** None.
- **Handoff:** Record reviewed results in this effort and leave installed
  adoption and broader inventory acceptance with their existing owners.

## Context

The Worktrees refresh owner already tracks generations and monotonic expiry.
Bridge combines several independent observations. Local cache diagnostics
currently conflate expired and incomplete data. Foreign discovery can affect
the local aggregate, and the fleet fold treats failed observations as
incomplete hosts. #16758 independently fixes one way a live native process
can be omitted; that evidence must not be weakened to implement reporting.
#16678 and #16760 own adjacent latency, reader admission and identity work.
Keep this slice at the reporting boundary; investigate anomalous reader age
without changing the reader or carrier under this issue.

## Request

Public-safe decision excerpts:

> 'complete' must NEVER include unreachable hosts

> freshness budgets are PER-SOURCE

For reachable hosts, require all expected authoritative evidence within its
own budget. Unreachable hosts appear only in `unreachable_hosts`, with a
reason and last-seen evidence when known. Distinguish stale from incomplete,
retain compatibility aliases during migration, and update CLI and skill
guidance on trust and reprobe. Use live push via the existing hub/feed:

> design hosts/sources to publish freshness/liveness change events so a
> consumer subscribes instead of re-sweeping.

Write the second slice's design note before implementation. Escalate a
proposed scope expansion before executing it.

## Scope Approvals

Reviewed source PRs through required CI and merge to `dev`. No forced rollout,
service restart, session changes or additional transport polling. Separate
any deployment or adoption claim from source completion.

## Plan

### Phase 1 - Freshness and reachability reporting

- [x] Expose each source's `last_attempt_at`, `last_success_at`, `in_flight`, `budget_s`, freshness state, health and authority using existing observation owners. #16768
- [x] Separate `local_cache_stale` from incomplete; retain the deprecated combined diagnostic and distinguish caller wait limits from source budgets. #16768
- [x] Compose `fleet_summary`, reachable-only `complete`, `unreachable_hosts` and the transition-only `complete_strict`; never certify an unobserved fleet. #16768
- [x] Document trust and reprobe behavior, version skew and the compatibility window. #16768

### Phase 2 - Live freshness and liveness updates

- [x] Write the [hub/feed design note](push-contract.md), covering authoritative producer, event identity, initial state, transitions, expiry, reconnect, gaps and mixed versions.
- [x] Deliver the reviewed subscription contract without recurring SSH sweeps or changes to transport custody. #16774

### Phase 3 - Qualify the reporting boundary

- [ ] Keep local inventory-only sources advisory for negotiated coverage without discarding their cached rows or waiving strict exact absence checks.
- [ ] Distinguish a live host wrapper without native identity from an identified conversation with unconfirmed activity; keep an unknown workspace unassigned.

## Validation Plan

- [x] Fake-clock tests cover structurally complete but expired observations, overdue in-flight refreshes, failed refreshes and independent source budgets. #16768
- [x] Composed home/peer tests cover advisory degradation, reachable partial and legacy peers, known versus unknown last-seen evidence, and all-unreachable fleets. #16768
- [x] Verify ordinary JSON/text consumers distinguish absence from unknown and do not duplicate unreachable hosts across fleet results. #16768
- [x] Drive expiry, publication, reconnect and version skew through the existing feed boundary; demonstrate no SSH probes are triggered by subscription. #16774
- [x] The original reporting and feed slices passed affected tests, review and required CI before merge. #16768, #16774
- [ ] Test absent and cached inventory-only sources across negotiated and strict readers, and anonymous Host rows across the fleet fold; verify the promoted correction on the selected runtime.

## Proposal

The reporting fold uses authoritative evidence at the observation owner.
An answered request that cannot supply compatible inventory is a reachable
partial result, not a successful empty inventory. A failed transport does
not produce routable rows, and without trustworthy last-seen evidence the
timestamp is unknown. A fleet with no reachable hosts is not complete.
Preserve existing timing and routing semantics in Phase 1; reuse the existing
authenticated hub/feed in Phase 2.

## Journal

- [2026-12-17 - Kickoff](journal/2026/12.17-kickoff.md)
- [2026-12-17 - Reporting slice merged](journal/2026/12.17-reporting-merged.md)
