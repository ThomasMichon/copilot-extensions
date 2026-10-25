# Automatic-update policy and maintenance controls

Parent: [Testing guide](../../TESTING.md).

The units in `tools/promotion_unit_tests/test_automatic_update_policy.py`
exercise the actual shared automatic-policy function bodies without importing
the native execution owner. Their source AST, strict automatic/manual identity,
queued-policy predicate, optional legacy parser dispatch, independent-cell scope
and actual read-only Manager controls are source-bound in the same packet.
The early bootstrap control binds its explicit addressed root rather than an
ambient default and preserves the mandatory veto with an older policy reader.
Controller discovery is inert in these units; no worker, shell, installer or
desktop actor starts. The separate Manager
`test_installation_maintenance_control.py`,
`test_installation_automatic_updates.py` and production Configuration tests
exercise real TOML persistence, canonical switch-controller effects, payload
delivery, confirmation/cancellation and refresh in private fixtures. The existing
`test_launch_update_requests.py` matrix executes each available native shell
against a synthetic engine, retaining `--auto`, strict unsupported-flag refusal,
single submission and separate no-update behavior. Platform skips are not native
qualification, and the consoleless desktop observer remains a separate opt-in.
Queued launch controls also distinguish the maintenance veto from a software
hold during intentional `--no-update` reconciliation, while borrowed Manager
execution retains each request's selected override, including an empty default.
Real config-writer subprocess interleavings cover source/runtime-source edits
and stale maintenance confirmations under one bounded native lock.
`libs/bootstrap-killswitch/tests/test_mutation_process.py` checks actual
Bash/PowerShell/Python writer lock contention, release and recovery, plus exact
audit-byte conditional mutations. Available Linux PowerShell evidence is not
Windows PowerShell or Windows byte-lock qualification; run the same selected
native controller controls through each supported Windows host separately.
The controller and Manager packets also cover `missing/../hold.json` with an
absent intermediate directory, path-bound confirmation and linked-leaf refusal.
The actor-free automatic-policy controls bind a relative Manager root to the
retained caller cwd, refuse missing/relative cwd for automatic admission, and
keep explicit requests exempt. The durable queue counterpart changes policy
after enqueue and drains from a different directory before synthetic effects.
Borrowed Manager/engine controls retain the caller directory through the second
policy check, including absolute, relative and current-user-home roots, while
restoring the worker's original policy/hold selection afterward. Direct Manager
checks retain their own invocation directory.
The retained lifecycle deadline and guardian-pair units substitute their native
Windows path-owner/file-open boundaries, retaining actual cleanup/deadline and
byte-reader logic. Native ownership and file-sharing custody are not unit evidence.

Manager's separate `test_update_driver_cli.py` packet retains automatic-owner
identity through a real private SQLite queue and authenticated borrowed custody.
It pauses after admission, disables or changes the owner, and requires no engine
dispatch or Manager installation; unchanged-owner controls exercise the callback
without recursive transaction locking. Later callback disable and trigger
relabeling refuse before Manager installation. Product bodies remain synthetic,
so these controls do not qualify installed engine/controller execution or native
startup. Update-driver's `test_authority.py` holds the first schema publication
open while a read-only authority inspection observes the pristine database.
Guarded/incomplete, foreign-table and unsupported-version controls still refuse.
