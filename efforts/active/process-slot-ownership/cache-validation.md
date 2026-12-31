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

## Regression discrepancies observed before reconciliation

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

These failures were the starting evidence for the following bounded correction,
not waived assertions or changes to the historical captured artifacts.

## 2026-12-15 - Fixture and capture-import reconciliation

The current assertions now enumerate the additive row field, health capability
map and telemetry descriptor, and session-creation defaults explicitly while
retaining exact whole-value comparison. No historical fixture was rewritten.
The capture portfolio imports the current queued-answer timeout test rather
than its obsolete withdrawal name, and includes the registration-cleanup and
overdue-unclaimed-answer cases that replaced the old lifetime assumption.

The isolated exact cache, registry, live-question and HTTP-51/52 capture files
collected successfully. A bounded expression selected the complete cache,
registry and live-question files plus the three affected imported lifetime
cases in both capture portfolios: **175 passed, 1,268 deselected in 23.29
seconds**, with cleanup verified. The real two-second render and ten-second
wait assertions ran unchanged. The deselected capture cases were collected,
not claimed executed; no broad plugin or native-platform acceptance follows.

The standalone whole-tree contract checker still fails on existing HTTP-52
closure inventory and stale registry hashes, including files untouched by
this correction. Supplying the current base does not narrow that check.
This result remains an open contract-registry acceptance item; passing Python
fixture assertions must not be presented as a passing whole-tree registry
attestation. No source hash, provenance record or historical artifact was
updated merely to erase that evidence.

The independent evidence-capture runner's live selection is now reconciled:
`tools/bridge_http52_evidence.py` selects the current timeout case (one),
cleanup/reopen cases (four) and expiry cases (three), not the removed withdrawal
name. Its frozen historical inventory remains unchanged. This fixes live
selection/counts, not the separate closure/hash drift or a fresh full capture.
Validation of the original captured checkpoint keeps its exact original probe
map, independently of live capture selection. A checkpoint-pinned retained spec
uses the original baseline map; the live map is derived from a copy, never the
reverse. Regressions cover later live additions, recaptured on-disk packets and
malformed provenance delegated to shared validation without an adapter crash.
The synthetic original-checkpoint test pins the complete original probe-map
digest, not merely the replaced timeout entry, so it remains meaningful after
the on-disk primary is recaptured. The original required CI unit manifest and
manual historical guard selection did not include this new tools test.
The seventeen synthetic cases are now re-exported under `tools/promotion_unit_tests/`
for the existing required unit runner and its coverage/effect contract. The
on-disk packet is release-excluded input, so its read is not admitted there.
The manual capture job explicitly executes all eighteen cases, including that
on-disk comparison, under a two-minute step bound after recapturing the primary.
No unsupported standalone PR pytest step, widened release scope, new job,
matrix, secret, privilege or full-capture completion claim is introduced.
Eight cases reject boolean, float, null and string probe counts through both
registry validation and export/materialization. The exact-type check belongs
to the shared packet validator, so no publication path bypasses it.
Three more cases ensure a null, array or string packet reports a validation
error rather than aborting the registry check.

The required whole-file typing ratchet also exposed legacy untyped helpers in
the touched cache/contract test modules. Explicit fixture/callback annotations,
owner imports, typed test-double boundaries and Optional assertions now pass
strict MyPy for both Linux and Windows targets. The same bounded behavioral
selection then passed **175 cases, 1,268 deselected in 23.41 seconds**, cleanup
verified. The health assertion pins `"live_message_inspection": 1` literally,
independently of the producer's capability constants.
The complete 56-entry health capability expectation is now literal, including
durable messages, state-gated resume and guarded placement admission, so producer
renames cannot silently update the consumer assertion.
The retained/current probe-selection regressions pass (seven cases); all five
touched Python files pass strict Linux and Windows type targets.

The four imported retention cases now also assert the actual registration
transition (deleted, taken-over or expired), before reopening the database,
alongside byte-for-byte queued-answer preservation. A no-op sweep cannot
satisfy those witnesses. The affected selection still passes 175 cases in
25.10 seconds; all six touched Python files pass both strict type targets.

The final cache/contract selection passes 138 cases in 16.93 seconds, including
an explicit identity check for Bridge's supported protocol facade and all ten
Driver-owned reexports. Probe counts require exact JSON integer types; the
eighteen local checkpoint cases pass, and the seventeen synthetic cases are selected
by the required unit export. All eight changed Python files pass strict Linux
and Windows type targets: four Bridge test modules, the HTTP52 facade, shared
retained validator, checkpoint tests and required-unit re-export. The canonical
ratchet reports eight physical files across two projects, four per project for
each platform. Earlier four/five/six-file counts above describe the preceding
validation stages, not exclusions from the final strict gate.

## 2026-12-17 - Windows regression recheck after inventory changes

On `f5ee6a42db`, an 18-file selection passed 634 cases and skipped four, with
three exact-shape failures. The merged subtree targeting and isolation
readback changes (#16612, #16696) added a health capability and nullable
session-create fields. The assertions now name those values explicitly;
the historical fixtures, whole-value comparisons and runtime stay unchanged.

The corrected Windows run passed **696 cases with four skipped** in 137.09
seconds. The isolated plugin runner remained under the outer ten-minute test
supervisor bound and cleanup was verified. The four skipped cases require a
native POSIX process group and cannot establish Windows or Linux custody from
this run. The exact files under
`plugins/agent-bridge/tests` were:

| Coverage | Test file stems (each prefixed with `test_`) |
|---|---|
| Rendering, source evidence and retained refresh | `worktree_discovery_admission`, `worktree_render_cache`, `worktree_source_evidence`, `inventory_runtime_continuity`, `worktree_inventory_posix` |
| Fleet/local inventory, optional peer and contract evidence | `target_inventory`, `worktrees_get`, `bridge_fleet_inventory`, `bridge_owner_observations`, `bridge_freshness_coverage`, `sibling_worktree_plugins`, `contract_registry`, `http_targets_contract` |
| Exact worktree actions and ownership | `worktree_metadata`, `worktree_exact_resume`, `worktree_lineage_authority`, `worktree_lineage`, `worktree_ownership` |
| Namespace admission and worker lifetime | `cli_namespace_resolver`, `cli_namespace_worker_ownership` |

This includes local-only progress while a remote read is slow and protection
against stale publication, not proof of same-source native exclusivity between
the fleet and local-only lanes. The latter still needs a test with the local
read itself held in flight.

The read-only whole-tree checker still reported HTTP-52 closure and stale
fingerprint discrepancies. The [contract evidence policy](../../../plugins/agent-bridge/contract/README.md)
reserves recapture for deliberate protocol-evidence work; it is not part of this
focused regression run. No registry hashes or capture artifacts changed.

## Next acceptance

The fixture assertions and earlier capture imports are reconciled in the
bounded selections above. Keep the eighth amendment clause and parent
regression gate open for the remaining whole-tree registry reconciliation
and wider platform evidence, rather than claiming the entire portfolio green.
Native holder/tree settlement, global ownership, broader admission and
authorized external rendering adoption remain separate parent gates.
