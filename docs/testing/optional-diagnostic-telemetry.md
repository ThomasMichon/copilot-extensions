# Optional diagnostic telemetry

Manager's `tests/test_launch_update_requests.py` native lane checks the user-local
automatic-maintenance veto in both Windows shells and POSIX Bash, including
malformed/unreadable policy and preserved launch continuation. Its real-driver
control separates pending-request coalescing from a distinct project and keeps
each native handoff's 20-second bound. The enclosing integration item has a
120-second aggregate budget for up to three handoffs, a cold-owner handshake,
and canonical drain; this is not a production timeout or required-unit CI
expansion. Run it with `tools/run-plugin-tests.py worktree-manager --test-file
tests/test_launch_update_requests.py`.

Manager's source-native consumer lane is documented in
[`worktree-manager/docs/source-observation.md`](../../worktree-manager/docs/source-observation.md).
Select its `test_performance_observation.py`, `test_performance_native.py` and
production Picker `test_launch_trace.py` with the existing bounded runner.
The native process/window controls are explicit integration work, not additions
to the required pure-unit packet. Its report distinguishes real source refresh/
input callbacks from unavailable headed paint and production row authority.

The shared `libs/process-telemetry` contract is exercised by its real Bridge
consumer. Run the bounded runner for `agent-bridge` with
`--test-file tests/test_process_telemetry.py --test-file tests/test_telemetry.py`
and for `agent-dispatch` with `--test-file tests/test_telemetry.py`.
Add `--test-file tests/test_spool_append.py` to Bridge for the shared synchronous
append contract: native thread/process contention, Unicode paths/bytes,
one append-only Windows handle per record, and failed/short-write cleanup
without suffix retries. All inputs are synthetic and use runner-owned files.
These tests prove bounded producer behavior and compatibility, not native
startup latency or OpenTelemetry export. Threaded blocked/throwing sink controls
belong to the on-demand integration portfolio, not required unit-only CI.
The [reviewed effort](../../efforts/active/performance-telemetry/README.md) retains
native boundary, actual SDK/local receiver and overhead qualification.

For the optional export lane, explicitly prepare the isolated test environment
with `agent-process-telemetry[otlp]` using the source library and the same
seven-day dependency policy, then select `tests/test_otlp_telemetry.py` in the
Bridge runner. It uses an owned port-zero loopback receiver and synthetic
protobuf file readback, never a shared collector. A missing extra skips the
module and is not passing wire proof. Normal producer installs remain SDK-free.

For the closed source Logs/Metrics adapter, add
`--test-file tests/test_otlp_signals.py` to the Bridge selection. Its pure models
run without the SDK; genuine protobuf cases explicitly skip when the optional
extra is absent. The floor and currently seasoned SDK/proto/proto-common
resolution are 1.45.1. Required unit CI is not widened into the native portfolio.
The owned port-zero fixtures cover actual public SDK objects, official protobuf,
partial/unsupported/malformed ACKs, total-batch slow-drip deadlines, per-signal
loss accounting and trace-only compatibility. No SDK-private encoders, global
providers, environment mutation or extra producer workers are used.
Manager's source-observation selection includes the same-writer SDK/readback
control; its receiver is a finite test fixture, not the shared collector.
Actual native Logs/Metrics receiver qualification and installed enrollment stay
separately authorized in the [reviewed plan](../../efforts/active/performance-telemetry/structured-signals.md).
