# Optional daemon-instance lifetime acceptance

`tools/promotion_unit_tests/test_daemon_instance_creation.py` covers atomic
private inventory creation with Windows FFI doubles and a real portable
directory/lock/record/cursor roundtrip. It keeps existing owner admission,
borrowed runtime anchors, binary descriptor handoff and lazy native imports
unchanged. These admitted units are not native Windows qualification.

The contained Windows selectors
`libs/agent-procutil/tests/test_daemon_instances_native.py::test_created_private_inventory_entries_use_token_user_owner`
and `::test_created_private_file_preserves_binary_bytes_and_noninheritance`
check actual new-entry TokenUser ownership and raw bytes/noninheritance.
The same contained file's
`test_private_creation_survives_concurrent_cold_layout[directory]` and `[file]`
force simultaneous cold layout misses and interleaved creation in two native
threads, retaining actual ownership and descriptor checks.
Run them through the existing bounded process-tree owner with fresh test
storage. A same-user parent/child control whose TokenOwner differs must also
exercise actual reservation through the retained Git-Bash Manager callback;
the standalone creator tests do not replace that consumer boundary.
No existing-path ACL repair, installed-state migration or desktop observation
is needed for these ownership controls.

For #15704, the focused tools selector
`tools/test_daemon_exit_handle_native.py` runs two contained native Windows
cases with the explicit process-owner tier. It injects access denied at the
stop boundary, not at the OS observation boundary: the original Windows
handle starts unsignaled and either signals after the child exits or remains
live at the stop deadline. Both exercise real birth identity and cleanup
receipts. A held record stays intact until the fixture releases its child and
settles it without a signal. The JUnit property records the wait and receipt
outcomes. This qualifies original-handle cleanup, not the timing or activation
of a full Manager overlap.

`tools/clean-room/scenarios/leased-daemon-instances` is a credential-free Tier-P
source/native consumer proof. Use a fresh disposable Linux container, a
read-only candidate and its generated Python source archive, with compilers
absent. Its README defines the source publication and actual process/filesystem
assertions; neither construction nor normal startup compiles a native helper.

Run `tools/run-python --with pytest -m pytest tools/test_native_daemon_artifacts.py` for the artifact
contract controls. On a supported, prepared Linux build host, explicitly select
`PROCUTIL_NATIVE_ARTIFACT_ACCEPTANCE=1` and
`test_real_pure_wheel_and_source_archive_need_only_selected_python`
for pure-wheel construction/source binding and lifecycle qualification through
the actual installed interpreter. Its shell controls have no compiler or Python
command on PATH and explicitly select the supported interpreter. Installed tests
retain the canonical per-test inventory fixture; outer-tool imports are not
substitutes for the installed interpreter. This lane remains opt-in rather than
enlarging required unit-only CI.

`tools/run-python --with pytest -m pytest tools/test_cleanroom_daemon_fixtures.py` checks finite
Gateway-fixture custody and environment restoration on success/failure, plus
host refusal for the synthetic production-control probe. The existing
process-hygiene scenario retains its full six-scenario flood thresholds; its
daemon roles inherit shared test custody while transient clients remain light.
Supply the installed shared package or an explicit candidate source through
`CR_PPC_PROCUTIL_SOURCE`/`CR_HARNESS_MOUNT`.

Run both `tools/check-daemon-coverage.py` and `tools/check-headless-launch.py`;
visibility flags and lifetime attribution are separate contracts.

`tools/on_demand_tests/test_scratch_copy_boundaries.py` is an explicit filesystem
packet for the bounded, isolated development-test lane. It checks scratch
exclusion before source/test copying and strict link refusal in unfiltered
build contexts. It is not enrolled in the eligible unit packet.
