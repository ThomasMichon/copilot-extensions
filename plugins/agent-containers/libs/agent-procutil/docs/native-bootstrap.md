# Finite native bootstrap receiving

`daemon_instance_bootstrap.ps1` is an explicit, finite receiving path for a
source-admitted Windows bootstrap that must establish its interpreter. It is
not a missing-Python fallback for `daemon_instances.ps1`, a launcher, an
installer, or a resident-service entrypoint. Ordinary prepared-Python behavior
is unchanged.

The receiver requires stock Windows PowerShell 5.1 and plain local NTFS paths.
Import and `Get-CENativeBootstrapCapabilities` start no process and create no
inventory entry. Capability discovery reads the addressed source archive's
native-bootstrap contract; incomplete or unsupported receivers refuse before
reservation. No native source compilation or emitted interop is used.

## Custody and lifetime

The caller retains its existing source/publication admission and independent
process-creation owner. `New-CENativeBootstrapReservation` records the service,
source, runtime anchor and original launcher in the canonical private instance
inventory before creation. `Set-CENativeBootstrapProcess` binds the retained
`Diagnostics.Process`, and the actual child calls
`Enter-CENativeBootstrapGuard` before bootstrap work.

These are `finite-worker` control records, with no application-artifact
declaration or deletion authority. A finite operation budget is mandatory and
cannot exceed two hours. An optional absolute deadline and an active parent's
original deadline can only shorten it. This is an operation bound, not a TTL
for an ordinary production daemon.

One in-process PowerShell runspace observes the addressed record and retires
its own retained process at expiry. It neither renews a lease nor scans the
inventory. Bounded children must remain under the caller's existing private
child containment, and independently accepted children require their own
instances; this receiver does not supply or replace either owner.

Test instances require the canonical `daemon_test_lifecycle` declaration with
native-bootstrap renewal support. The existing lifecycle owner renews the same
record. Bootstrap deadlines use explicit `windows-qpc-v1` timestamps
(`Stopwatch` / Python `perf_counter`), so wall-clock rollback and interpreter
handoff cannot restart the original operation or maximum test lifetime.
Interactive tests retain their explicit pause-tolerant policy.

Only positively refused creation or an authenticated, observed pre-admission
exit can cancel an untouched reservation. Unknown launch/admission outcomes
retain the original record. Normal completion marks work finished; the existing
finite-worker cleanup owner still requires observed kernel exit before settling
a production control record.

## Prepared handoff

After the foundation owner validates its actual interpreter, it calls
`Complete-CENativeBootstrapGuard -Python <validated-executable>`. The receiver
uses the existing authenticated shell transport to query the prepared runtime's
feature contract, then admits the **same process and instance** into its
prepared guard before ordinary installation or general-purpose work.

The prepared receiver validates the original service, source, runtime identity
and immutable bounds, establishes its existing descendant Job, and atomically
publishes the prepared phase. Only a correlated reply releases the native
monitor. Failed or interrupted handoff is not an ordinary installation receipt
and never authorizes replay. `Exit-CENativeBootstrapGuard` closes the admitted
guard when the finite caller's work returns.

The native runtime anchor uses an explicitly tagged NTFS volume-serial/file-index
representation, queried directly by both receivers; it is not a truncation of
Python's normal 64-bit-volume/128-bit-file identity. Normal records retain that
existing identity. Unknown native identity formats refuse rather than falling
back to a pathname, timestamp or PID.

## Evidence boundary

`test_daemon_instance_bootstrap.py` covers the paired protocol and clock rules.
`test_daemon_instance_native_bootstrap.py` exercises actual stock-PowerShell
reservation, native expiry, same-instance prepared handoff and canonical test
renewal with Python and UV absent from the product PATH. The prepared-handoff
control supplies its interpreter only at that explicit transition.

These receiver controls do not qualify a cold installer, independent daemon
creation, caller-Job loss, or a consumer's complete native portfolio. Adoption
and that original portfolio remain separate gates in the
[leased-instance effort](../../../efforts/active/leased-daemon-instances/README.md).

See also the [process library reference](../README.md#attributable-instances-and-explicit-test-lifetime).
