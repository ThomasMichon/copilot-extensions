# Cache reader validation evidence

Continuation of [Process Slot Ownership](README.md) and its
[render/refresh amendment](reader-render-latency.md).

## Source and execution

On 2026-12-15, tested source `a8254273ddded0ec9ca665e63f042781fb33d300`.
The existing isolated runner executed the exact files
`tests/test_worktree_render_cache.py` and `tests/test_contract_registry.py`
for Agent Bridge, through an outer bounded test supervisor on native Windows.
The job retained its ten-minute absolute bound, native process containment
and verified cleanup. It produced **134 passed, 3 failed in 16.42 seconds**.
This is not a full-suite pass or native Linux/running-consumer qualification.

The earlier `-k test_worktree_render_cache` invocation collected other plugin
files before applying its expression. Collection failed before execution:
`test_http51_capture_probes.py` imports the absent
`test_unclaimed_timeout_withdraws_and_missing_required_field_refuses` from
`test_live_questions`; `test_http52_capture_probes.py` imports that capture
module and fails transitively. Exact-file selection resolved evidence
collection for this slice, not those broader failures.

## Amendment evidence

All names below are in `plugins/agent-bridge/tests/test_worktree_render_cache.py`.
These passing behavioral cases establish seven focused clauses:

| Clause | Current passing evidence |
|--------|--------------------------|
| Actual cache render latency | `test_real_route_cold_render_under_two_seconds`, `test_real_route_large_published_warm_snapshot_under_two_seconds`: real ASGI HTTP response/serialization assertions, blocked source and 10,000 published rows |
| Existing source projection | `test_warm_source_generation_and_failed_peer_preserve_inventory`, `test_explicit_live_refresh_bypasses_manager_result_cache`: actual source-parser/projection seam and existing `--fresh` behavior |
| Unknown/stale/failed/empty distinction | `test_unavailable_stale_and_empty_sources_are_distinct`, `test_invalid_inventory_is_not_confirmed_empty`, failed-peer preservation |
| Single holder and cancellation | `test_live_refresh_queues_once_behind_cached_holder_without_overlap`, `test_live_route_real_ten_second_wait_and_cancelled_caller_keep_holder` |
| Real explicit wait | The real ten-second route test, fast-success and partial-peer cases: measured wall wait, pending holder and eventual completion, not a mocked duration |
| Replacement/shutdown fencing | Provider-swap, routing-change, repeated-replacement and bounded-shutdown tests retain holder chains and reject old publication |
| Protocol compatibility | Client version/unknown-metadata cases and `test_legacy_cold_route_still_blocks_and_fast_refresh_meets_goal` preserve old-daemon/old-client shapes and unknown evidence |

The tests assert the two-second render and ten-second wait boundaries directly.
Their aggregate runtime is not substituted for either latency measurement.

## Remaining regression clause - not complete

Three exact-schema assertions failed without a runtime change in this slice:

- `test_stable_row_owner_preserves_the_complete_serialized_fixture`:
  actual row adds `live_session_ids: None` to the retained generation-36
  row fixture. The assertion must be reconciled with the current row contract;
  do not rewrite historical evidence or silently drop the new field.
- `test_health_fixture_matches_route_serialization`: the route advertises
  additional capabilities beyond the test's exact expected mapping
  (including `bridge_inventory: 3`).
- `test_session_create_request_fixture_proves_unknown_field_tolerance`:
  the model adds `anchor_break_glass`, `anchor_direct` and `dispatch_origin`
  defaults beyond the test's exact expected mapping.

The first is directly within cache row compatibility. The other failures
limit the broader wire-regression claim; their owning behavior must be
reconciled rather than weakening assertions merely to close this checklist.
The two capture-module collection errors also remain unresolved and prevent
claiming a green broad plugin run.

## Next acceptance

Reconcile these source-owner fixtures/imports through their applicable owners
and rerun the affected bounded selections. Keep the eighth amendment clause
and parent regression gate open until their required evidence is green.
Native holder/tree settlement, global ownership, broader admission and
authorized external rendering adoption remain separate parent gates.
