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

## Explicit cold launch

`native_bootstrap_launch.ps1` supplies `Start-CENativeBootstrapProcess` for an
already source-admitted, finite cold bootstrap. It reserves through the receiver
above and returns the actual pinned PowerShell `Diagnostics.Process` only after
matching native admission. It is not selected when an ordinary daemon launch
fails or an arbitrary caller cannot find Python.
An authenticated normal finish before the parent observes the running phase is
also a successful launch; the returned retained process still supplies its exit
status. A failed-launch settlement is not treated as that normal finish.

The durable Windows path creates the stock `conhost.exe --headless` host through
the existing WMI creation boundary, requesting both `DETACHED_PROCESS` and
`CREATE_BREAKAWAY_FROM_JOB` as the ordinary durable owner does. A refused
creation does not retry without breakaway. This gives stock PowerShell usable console
handles without a visible console or an inherited caller Job. The factory
authenticates the retained console process against its complete creation
command, then authenticates its direct PowerShell child against the exact
nonce-bearing command before binding that child's kernel identity. The two
accepted executable spellings differ only in conhost's removal of unnecessary
executable quotes; arguments are never matched loosely. The environment is
passed explicitly through process startup, not serialized into the command.
An unknown WMI outcome retains its reservation and is never replayed through
another launch mechanism.

`COPILOT_EXTENSIONS_TEST_CONTAINED=1` instead uses ordinary windowless creation
inside the caller's Job. The child has a separate startup monitor bounded by
20 seconds and the original absolute operation deadline, followed by its native
instance guard before target work. Normal return explicitly closes that guard
before process exit. The stock headless console ends with its client; native
controls verify both identities settle. This launcher does not provide
containment for bootstrap tools: callers must still use the existing bounded
child owner, and separately accepted foundation producers need their own
instances.

## Evidence boundary

`test_daemon_instance_bootstrap.py` covers the paired protocol and clock rules.
`test_daemon_instance_native_bootstrap.py` exercises actual stock-PowerShell
reservation, native expiry, same-instance prepared handoff and canonical test
renewal with Python and UV absent from the product PATH. The prepared-handoff
control supplies its interpreter only at that explicit transition.

The factory controls additionally prove actual caller-Job loss, contained-mode
suppression, explicit environment/cwd and normal exit/console settlement.
A real-child barrier also finishes the guarded target after the factory reads
`running`; the next final snapshot must accept normal completion without adding
`spawn_failure`.
Controlled WMI snapshots with real retained process handles cover console and
child command mismatches, child-parent mismatch, and original processes that
exit before verification despite a matching subsequent snapshot. These do not
claim actual operating-system PID reuse. Factory cleanup kills only verified
owned identities; an unrelated live control remains untouched, and the matching
pre-admission failure control requires both owned processes to exit.
Neither group of controls qualifies a complete cold installer or a consumer's
original native portfolio. Adoption and that portfolio remain separate gates in the
[leased-instance effort](../../../efforts/active/leased-daemon-instances/README.md).

See also the [process library reference](../README.md#attributable-instances-and-explicit-test-lifetime).
