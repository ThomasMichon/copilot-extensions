# Process Slot Ownership

- **Slug:** `process-slot-ownership`
- **Repo:** copilot-extensions
- **Created:** 2026-10-10
- **Status:** Active
- **Coordination:** #3963, retained discussion after redundant tracker closure
- **Vision:** `visions/plugin-services`, work-coalescing-singleton;
  `visions/agent-fabric`, claimed-resource-not-reclaimed

## Goal

An outstanding reader retains its role slot until the actual holder finishes.
Caller timeout, cancellation, or a resource-budget breach does not establish
that the holder is gone. Coalesce equivalent work, suppress repeated admission
when it overruns, expose incomplete observations, and preserve ownership-safe
cleanup. Do not replace a slow holder with an overlapping attempt merely
because its result is no longer eligible for publication.

## Guiding Intent

Retain real holder ownership independently of caller waits and publication.
Reuse delivered primitives; never turn unknown liveness into permission to
reclaim a role or process.

## Request

The [historical plan and journal](historical-plan.md) preserves the original
request, reviewed decomposition and prior evidence. The
[render/refresh amendment](reader-render-latency.md) retains the operator's
under-two-second cache-render and ten-second explicit-refresh wall goals.
Numeric CPU enforcement remains deferred. Native execution deadlines,
inline fallback, uncertainty, source fencing and actual holder accounting
remain independent obligations, not inferred from a passing caller wait.

## Participants

| Participant | Responsibility | Reached via |
|-------------|----------------|-------------|
| Process ownership driver | Bounded source slices and validation | #3963 discussion |
| Process registry driver | Independent operational membership/query service | #5559 canonical work |
| Lean lifecycle driver | Independent launch/handoff reduction | #5579/#5664 canonical work |

## Coordination

Announce one continuation slice at a time on #3963 before editing; one writer
per slice, no overlap or implicit transfer. The issue's redundant tracking
closure did not close this effort or retire its discussion. Preserve other
owners and source/resource custody. Reuse existing primitives; do not build a
competing registry, resident helper or whole-catalog implementation.

## Context

Existing OS leases, pane/stdio/generation tethers, health descriptors and
patterns are delivered foundations. Retained namespace coroutine and native
enumeration holders, bounded wall admission, optional CPU observations and
provider-local role accounting are merged. Cache rendering and explicit live
refresh merged in #6672 (`11bdbebf4dad335ff244e166dc5d3b2a9e75758e`).
These mechanisms do not prove global logical ownership, complete native
settlement or authorized consumer adoption.

The [current cache evidence](cache-validation.md) distinguishes passing
behavioral assertions from collection/fixture failures. Render capability
37, not the development-time generation 36, is the merged protocol floor.
Historical fixtures and journal claims are not rewritten to the current
HTTP protocol generation.

## Plan

### Continuation A - Consolidate current contracts and evidence

- [x] Inventory existing leases, reader/probe coalescing and outstanding seams;
      preserve separate registry/lifecycle ownership; reviewed plan #6091.

### Continuation B - Preserve outstanding reader ownership (Phase 6)

- [x] Retain same-provider and superseded coroutine/native holders through
      cancellation and bounded shutdown; fence late publication separately.
      Exact earlier claims and merged evidence remain in the historical plan.

### Continuation C - Reader budgets and circuit-first admission (Phase 6)

- [x] Deliver bounded CLI wall-admission circuits, optional owned CPU
      observation/wiring/provenance and provider-local role totals, without
      numeric enforcement.
- [x] Implement cache-backed rendering and explicit refresh (#6672).
      Focused regression closure remains separately tracked below.
- [ ] Resolve the remaining [cache regression validation](cache-validation.md)
      and its eighth amendment clause; do not treat partial green as completion.
- [ ] Define wider role keys, expected wall/CPU costs, fanout and provenance;
      the [first source inventory](reader-role-inventory.md) records current scope and costs not yet measured.
- [ ] Extend bounded admission/circuit recovery without reclaiming live
      progressing holders or inventing numeric CPU limits.
- [ ] Define cooperative cancellation and exact identity/no-progress proof
      before whole-tree reclamation; no time-only kill policy.
- [ ] Expose accounting through existing observability/registry owners,
      distinguishing unknown from dead and stale from current.

### Continuation D - Release and validate adoption

- [ ] Complete the full validation matrix, normal release and authorized
      running-consumer acceptance; merge alone proves none of those.
- [ ] Resolve or explicitly transfer every remaining acceptance item before Done.

## Validation Plan

- [ ] Complete all eight [render/refresh validation clauses](reader-render-latency.md);
      seven behavioral clauses have current focused evidence, not full acceptance.
- [ ] Prove global role exclusivity, real owner-session-end release and
      successor-safe stale cleanup across Worktrees, Bridge and Dispatch.
- [ ] Prove same-role coalescing and cancellation-resistant coroutine/thread/
      native-holder accounting, provider fencing and bounded shutdown.
- [ ] Prove bounded circuit recovery and role accounting without unsafe
      reclamation, competing registries or mandatory optional dependencies.
- [ ] Prove exact-holder cooperative cancellation/no-progress whole-tree
      settlement; unknown liveness never authorizes release.
- [ ] Record native platform identity, detach, lock-release and crash-backstop
      evidence; record release and authorized running-state proof separately.

## Journal

Earlier entries: [historical plan and journal](historical-plan.md).

### 2026-12-15 - Merged cache implementation reconciled, regression gap retained

Confirmed #6672 merged and exercised current source `a8254273dd`.
The bounded exact cache/contract selection passed 134 cases and failed three
stale exact-schema expectations. Seven amendment clauses have current passing
behavioral coverage; the regression clause stays open with explicit failures.
The broad filename-expression run also exposed two unrelated capture-module
collection errors. See [the evidence and remaining gate](cache-validation.md).
No runtime source, historical fixture, execution bound or acceptance assertion
was changed. Parent ownership, numeric-policy and adoption gates remain open.

- [2026-12-15 - Bounded fixture/import correction](journal/2026/12.15%20fixture-import-reconciliation.md)
- [2026-12-15 - Worktree discovery wall-overrun admission and bounded crawl fan-out](journal/2026/12.15%20worktree-discovery-admission-fanout.md)
- [2026-12-20 - Discovery source exclusivity](journal/2026/12.20%20discovery-source-exclusivity.md)
- [2026-12-24 - Windows passive inventory custody](journal/2026/12.24%20windows-passive-inventory-custody.md)
- [2026-12-24 - Windows passive inventory settlement](journal/2026/12.24%20windows-passive-inventory-settlement.md)
