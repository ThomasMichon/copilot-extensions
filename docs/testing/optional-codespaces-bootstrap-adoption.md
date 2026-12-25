# Optional CodeSpaces bootstrap adoption

Independent Windows evaluator admission is a separate native packet:
`plugins/agent-codespaces/tests/test_bootstrap_python.py` covers the selector,
while `libs/payload-invocation/tests/test_evaluator_bootstrap_consumers.py`
covers both adopters' dispatcher routing, cleanup, complete SDK parity and
terminal refusals.
Use the existing bounded process-containment harness. Set
`EVALUATOR_BOOTSTRAP_TEST_PYTHON` to an explicit existing signed console CPython
base for actual native admission; a supplied but unfit fixture fails rather
than skipping. The consumer's real-admission case skips without this explicit
fixture. ABI stubs and platform/fixture skips are not native trust qualification.
These subprocess/registry/signature cases are not required pure-unit CI.

The manual `installation-context-full.yml` portfolio `codespaces-bootstrap`
qualifies the actual materialized legacy hook on fresh Windows and Linux
runners. It enforces the existing 15-second deadline and `{}` response,
Python-free cold stamp, overlapping cold supervisors, caller Job/group loss,
ordinary receipt/result, own-installed-payload drift, failed-candidate selection
preservation, healthy no-op and source-independent installed CLI/module/
distribution identity. The foundation must come from canonical payload
materialization, not a fixture's separately supplied source tree.
Windows additionally stamps the actual unmaterialized checkout shape, removes
that source, validates the retained complete local dependency graph and provisions
the real installed CLI from its snapshot. This protects the added driver
dependency; it does not replace #6909's separate copy/runner/native matrix.
POSIX legacy stamping retains its original payload pointer, so that Windows-only
snapshot regression is not relabelled as a POSIX contract.

No-write controls cover publication policy, no-self/pinned/nested invocation,
unsupported source/context and missing/skewed support. Provider/guidance hooks
are exercised independently after bootstrap refusal. Isolated adopted
disabled-Owner configuration and native enabled/disabled/unknown registration
adapters do not qualify live host registration, serving behavior or a CodeSpace
connection. Selected snapshots, command publishers, explicit installers, cells,
custom roots and #6909 acceptance remain separate.

The non-download subset uses `tools/run-plugin-tests.py update-driver
--test-file tests/test_first_use_codespaces_bootstrap.py`; the actual cold
construction test requires the existing platform-specific genesis opt-in.
The plugin smoke packet selects `test_bootstrap_driver.py`,
`test_bootstrap_check_reconcile_always_on.py`, `test_bridge_provider_manifest.py`
and `test_write_session_guidance.py` with the same runner. Heavy native matrices
remain outside required PR CI.

The on-demand Codespaces generation-repair packet uses
`--test-file tests/test_install_ps1_recovery.py --allow-explicit-tiers`.
Select `normal_entry_repairs` and `test_source_entry_` in separate bounded
invocations. The latter shares one disposable source installation across
initial-repair and repeat-reuse assertions; it does not raise the existing
120-second child, 180-second item or 300-second group limits. Both invoke the
real native install/update entry with private fake UV and real venvs, then
check the selected module and generated command, original slot/configuration,
completion, deployment identity and no repeated construction. Separate
`failed_repair_preserves` and `malformed_completion_state` selections cover
incoming failure and malformed incumbent evidence. Actor-free selection and
exact-source-receipt controls live in `tests/test_runtime_generation.py`.
These Windows source controls do not qualify live service registration,
CodeSpace connectivity, POSIX execution or installed rollout, and do not enter
the required unit-only CI packet.

The same packet's `install_stage_failures` selection checks actual nonzero
`install` and `provision` process exits for venv/package failure, with no
current selection or deployment manifest. The `install-incomplete-True`
normal-entry case covers `-Force` repair and healthy repeat reuse.
`marketplace_staged_uninstall_removes` constructs a real temporary venv through
the marketplace payload, invokes its generated command, then checks runtime,
selector and binstub removal while configuration, unknown state and the
original marketplace entry/manifest remain unchanged. Uninstall receives a
real external base interpreter, not only construction's fixture CMD wrapper.
UV package delivery and host-service
effects remain fixture boundaries; this is not full package or serving proof.

The on-demand Worktrees `tests/test_update_codespaces_recovery.py` packet joins
the normal collected update orchestration, real currentness probe, bounded
installer process/receipt owner and guarded Codespaces producer. Run
`tools/run-tests agent-worktrees --test-file
tests/test_update_codespaces_recovery.py --allow-explicit-tiers` on Windows.
A matching manifest with an incomplete selected slot must produce a usable
repair and generated command; repeat must skip the now-current runtime without
dependency writes. Failed incoming preparation must preserve the prior slot,
configuration and selectors. Machine participation, acquisition, the unrelated
engine and final host integration are synthetic boundaries. The test reuses
the Codespaces private-profile/fake-UV fixture and real disposable venvs, not a
mock successful installer. It does not qualify repository-shell fresh bootstrap,
real feeds, services, other portfolio members or installed rollout, and does
not add native cases or increase budgets in required unit-only CI.

`tests/test_installer_generation_shell.py` executes the real POSIX selection
and activation functions under Bash nounset, checking absent/present source
receipts, argument boundaries and GC with no keep arguments. It uses Git Bash
on Windows or the available POSIX Bash; `CODESPACES_TEST_BASH` pins an explicit
interpreter for stock macOS Bash 3.2 qualification. These are bounded shell
controls, not package construction or native macOS runtime qualification when
executed with another Bash version.

The shared predecessor-retention prerequisite uses the `runtime-source` target
with `--test-file tests/test_runtime_references.py`. Strict ordinary retention,
missing/regular-file predecessor pinning, cleanup exclusion and completed
candidate rejection remain separate assertions. The existing Bridge
`test_runtime_retention.py` and `test_failed_construction.py` packets cover
native competing holders, handoff, process death and failed-candidate custody.
Codespaces' `normal_entry_repairs and file` selection exercises normal update
and repeat from an actual regular file at the selected slot name. These
on-demand packets retain their existing bounds and do not widen required CI.
