# Optional busy-host Codespaces functional qualification

The manual `Installation context full` workflow's `codespaces-installer`
portfolio runs this complete packet on hosted Linux and Windows: materializer
and runner integration controls, snapshot-copy/support contracts, the full
canonical installer module, normal committed-HEAD materialization, and the full
materialized installer module. Windows retains all six disjoint installer
partitions. It records exact source identity, profile, outcomes and cleanup
inside one 7200-second functional envelope; required PR CI is unchanged.

For sustained host contention, explicitly select the test-only
`busy-host-functional` profile on the existing isolated runner:

```bash
tools/run-tests agent-codespaces \
  --test-profile busy-host-functional \
  --test-file tests/test_installer_engine_adoption.py
tools/run-tests agent-codespaces \
  --test-profile busy-host-functional \
  --test-file tests/test_snapshot_copy_contract.py \
  --test-file tests/test_installer_test_support.py
```

The devcontainer wrapper accepts the same profile and file selectors. It strips
both only from dependency preparation and preserves both for the offline test
pass; preparation still runs without importing tests.

The first command is run against both canonical and normally materialized
source for complete installer qualification. Keep the combined sequence,
including materializer integration, preparation and cleanup, within a finite
7200-second caller-owned containment envelope. The profile is opt-in and logged:
the adoption and copy modules' default item hang guards are 300 seconds instead of 60;
their 45-second native subprocess hang guards become 135 seconds; group and plugin
aggregate guards become 900 and 2700 seconds instead of 300 and 900.
The runner's unmarked-item default remains 30 seconds. All other fixture
deadlines remain unchanged.
Existing explicit 180-second item markers remain 180 seconds in both profiles;
300 seconds is the module default, not a blanket override. Explicit native-call
limits also remain unchanged.
The default item guard includes fixture setup and multiple separately bounded native
calls, so it is larger than the individual native-call guard.

This profile accepts only the three named test files, without keyword/portfolio
filters, host-state opt-ins or limit overrides. It preserves the complete
selected inventory, assertions, admission/refusal and immutable-input checks,
six Windows partitions, and 128-process/4096-MiB-memory/2048-MiB-temp caps.
No repository hash or load probe is a prerequisite. The runner passes a
test-only profile value to these fixtures and clears inherited profile state
for ordinary runs. Functional runs also clear inherited `PYTEST_ADDOPTS`, so
ambient collection-only or keyword options cannot silently replace execution.

A profile PASS is **functional evidence only**. It is not a PASS under the
original wall-time budgets, a performance or baseline qualification, or a
replacement for required CI. Record the profile, source commit, actual selected
outcomes/skips, elapsed times and cleanup result; retain failed standard-budget
runs separately. Default CI, production deadlines, unrelated test suites and
actual performance assertions are unchanged.

## SSH snapshot split gates under load

`tests/test_snapshot_payload_stability.py` uses real completed SSH/Worktrees
fixture runtimes with cold, uncompiled payloads. The ordinary contained runner
executes the actual writer and mesh wrappers through native PowerShell 5/7 or
POSIX Bash twice, requires a bound external-state snapshot and compares every
payload file and directory entry. Environment cache controls stay enabled to
cover their being ignored by isolated child interpreters. Platform skips are
not qualification, and this packet does not prove latency or host rollout.

The same opt-in profile also accepts only `agent-ssh`'s complete
`tests/test_snapshot_runtime.py` and `tests/test_snapshot_windows_visibility.py`
files, separately or together:

```bash
tools/run-tests agent-ssh --test-profile busy-host-functional \
  --test-file tests/test_snapshot_runtime.py \
  --test-file tests/test_snapshot_windows_visibility.py --junit-dir <reports>
```

Set `AGENT_SSH_WINDOWS_VISIBILITY=1` on native Windows to execute the real
windowless-parent observer. It requires the active accessible input desktop,
not a focused window. Without that opt-in/platform, its skips are not native
visibility evidence.

The functional positives use test-only 30-second optional-peer and 60-second
contributor envelopes, a 60-second fixture-compilation guard, a 180-second GUI
observer and 300-second native item guards. The disposable driver invokes the actual payload bootstrap, completed
SSH/Worktrees runtimes, admission/refusal checks and process-owner primitives;
it changes only the test's positive-call deadlines, not deployed source.
The profile keeps the complete selected inventory and the same runner resource
caps and aggregate bounds described above. No load probe or quiet host is required.

Qualification has separate gates: native functional assertions (including
zero surfaced windows/focus transitions and refreshed external-state reads),
strict production-deadline degradation/cleanup controls, and latency evidence.
The strict controls still require actual `TimeoutExpired` at the
10-second optional-peer and 15-second standalone contributor limits; optional-peer resolution
and execution descendants must both be reaped. An unrelated error or a missing
PID is not timeout/cleanup evidence. Those controls are never widened by the
functional driver.

Standalone controls do not qualify the consolidated `sessionStart` path.
That runner supplies a deadline of at most ten seconds to the SSH writer,
which reserves seven seconds for cleanup and shortens its contributors
accordingly. Raising the standalone ceiling does not extend the hook or
guarantee degraded local-profile delivery under its shorter deadline.

A functional PASS plus strict-control PASS may qualify the bounded functional
change when explicitly selected as its acceptance contract; neither establishes
original-budget availability, cold/tail latency or the composed two-second
target. Keep those unresolved under the existing latency objective
[#7935](https://github.com/ThomasMichon/copilot-extensions/issues/7935), retain
failed standard-budget results, and report each gate separately. Production
lookup and standalone contributor ceilings, inherited hook deadlines, ordinary runs,
required CI and fresh review are unchanged
by the functional test profile.

`tools/promotion_unit_tests/test_client_guardian_resources.py` exercises the real
client-to-guardian caller boundary with process/native-import value doubles and the actual
stdin bootstrap. It replaces each admitted executable member after snapshot,
checks the private runtime/procutil namespaces and preserved uncertain custody,
and refuses incomplete, malformed or oversized bundles before execution.
These are portable unit controls, not native Windows process, Job, lifetime
or desktop qualification. The release-helper verifier pins the retained
guardian's complete source shape without executing that actor during discovery.
