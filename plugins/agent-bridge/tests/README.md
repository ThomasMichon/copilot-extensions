# Bridge standalone helper qualification

Back to [Bridge](../README.md) and the [repository testing guide](../../../TESTING.md).

Run the actual prepared-helper and early source-entry controls in separate
raw/materialized partitions:

```text
tools/run-tests payload-invocation --test-file tests/test_codespaces_installer_bootstrap.py --allow-explicit-tiers -k "agent-bridge and raw and bash"
tools/run-tests payload-invocation --test-file tests/test_codespaces_installer_bootstrap.py --allow-explicit-tiers -k "agent-bridge and materialized and bash"
tools/run-tests payload-invocation --test-file tests/test_bridge_installer_paths.py --allow-explicit-tiers
```

Select `powershell` or `pwsh` on native Windows. The path-gated workflow keeps
these controls in their own eight-minute job packet, without adding them to
the retained command-readiness budget. It requires all **56 helper controls
per POSIX host**, **26 per Windows host**, and **28 POSIX path controls** without
skips. Windows additionally proves both real checkout-stamp layouts after
making their fixture sources unavailable, and both closed-wheel/native-driver
bindings with UV absent and no replacement selection.
The Bash cases additionally retain UV at a non-default root, both cached and
on PATH, across source-qualified stamp/status entries and layouts. Embedded
and trailing newlines retain candidate and selected-executable boundaries.
Cached UV under a colon-containing root is passed directly to the shared
selector, rather than rediscovered through POSIX PATH's colon separators.

The fixture uses actual offline UV and prepared CPython 3.11.18, poisoned
ambient selectors and the canonical raw/materialized support. It measures
repeated helper inspection/preparation, missing UV/request/interpreter,
early install/stamp/status handoff and unchanged durable state.
The cold-UV entry fixture replaces only the existing prerequisite owner's
transport with an inert copy and verifies that owner runs before helper
preparation; it does not introduce or qualify another downloader.
Source-identity operations reuse one selected helper within the entry.
Source-qualified Bash start/stop retain that parent selection through lifecycle
begin, source identity and lifecycle finish. Unqualified start/stop keep
lifecycle recording optional when prepared UV is absent.

POSIX normalization runs the actual native function with poisoned PATH Python.
It preserves relative/parent components, double-root spelling, home/user
expansion, spaces/quotes, literal backslashes and newline-containing paths
without requiring a Python prerequisite. The actual entry assignment also
preserves trailing newlines in the working directory or selected root.
Relative roots resolved from `/` retain the same spelling and installation
identity as their absolute equivalent, without manufacturing a `//` prefix.
Home and named-user expansion retain that same identity when the selected home
is `/` or ends in redundant separators.

Native skips are not passes. These are isolated source fixtures, not a
production install, service/startup migration, network acquisition or installed
adoption. Remaining removal and declared-project producers retain their separate
work and owners.

When PowerShell Core is already available on POSIX,
`test_bridge_bootstrap_pwsh_posix.py` reuses six inspection/source/snapshot
fixtures to catch parser and fixture-handoff errors locally. It does not
emulate Windows or replace either native Windows packet.

## Registry discovery

`payload-invocation`'s `tests/test_ssh_installer_registry.py` covers both SSH
and Bridge standalone dependency discovery. Select `agent-bridge and bash`,
`agent-bridge and powershell` or `agent-bridge and pwsh` through the same
contained test runner, optionally partitioning `raw` and `materialized`.

Each product has 28 raw/materialized controls per native shell: configured
path, source root and home expansion, Unicode/BOM/quoted YAML, malformed or
missing inputs, missing prepared support, vendored/checkout precedence and
source-qualified missing-vendor refusal. The real prepared interpreter runs
without site packages or ambient Python; registry, runtime, caller environment
and parent descriptors remain unchanged. Bridge additionally requires one
managed lookup when registry selection runs.

The optional native matrix requires every case and report without skips on
Ubuntu/macOS Bash and both Windows shells under the existing eight-minute
limits. Bridge's detached snapshot control also executes registry discovery
after its original source tree becomes unavailable, proving bundled parser and
capture closure rather than only checking copied filenames. These fixture-owned
controls do not install or operate a production service.

## Application construction and package feeds

`tests/test_bridge_installer_construction.py` in `payload-invocation` executes
the actual install, versioned update and legacy repair construction sections.
Each native shell has 12 raw/materialized controls with distinct prepared
bootstrap/application requirements, poisoned ambient selectors, missing managed
preparation and repeated successful construction. PowerShell's shared constructor
retains signed-base/OS policy, and environment restoration is checked on success
and exception through `tests/test_logger_installer_construction.py`.

The shared `tests/test_logger_installer_feed.py` matrix selects `agent-bridge`
for 30 actual admission/package-call controls per shell: caller/payload and
explicit UV configuration, pip environment/file/site precedence, relative paths,
malformed or missing support, and completed-slot reuse with invalid configuration.
The package caller's working directory is unchanged; neither ambient pip nor
ambient Python runs. The detached Windows snapshot executes this feed path after
the original checkout is unavailable.
Eight install/update-admission controls reject invalid feed configuration before
legacy migration or service-transition work while leaving completed-slot reuse
independent.

The native workflow gives these controls their own eight-minute packet on
Ubuntu/macOS Bash and both Windows shells. It requires every case/report without
skips. Optional POSIX PowerShell compatibility checks are local fixture checks,
not Windows acceptance. Source-removal and the wider producer inventory remain
separate; these controls do not claim installed adoption.

## POSIX no-flock interpreter selection

`tests/test_install_lock_bootstrap.py` executes the actual no-flock lock owner
with ambient Python traps. Its five controls cover prepared-interpreter selection,
missing, non-executable or directory preparation refusing before lock mutation
with an actionable preparation diagnostic, and the existing PID fallback when
the selected interpreter has no `fcntl`. The existing
`test_install_completed_slot_admission.py -k lock` controls retain descriptor,
contention and fallback coverage.

The existing Bridge bootstrap native packet runs all five selection controls
without skips on Ubuntu and macOS, within its unchanged eight-minute limit.
No new required-unit admission, lock protocol or installed-host qualification
is introduced. Explicit install/update/provision already prepare the managed
helper before entering the lock; missing preparation is not a reason to run
ambient Python or silently select the weaker fallback.

## POSIX routing-reader interpreter selection

`payload-invocation`'s `tests/test_bridge_routing_bootstrap.py` executes the
actual port, host, forward, predecessor-signature and pinned-drain readers
against fixture-owned routing tables in raw and materialized layouts. The
prepared bootstrap is independent of the incumbent application slot and
ambient Python; inherited Python selectors cannot affect its isolated reads.
Missing or invalid preparation retains fail-closed forwarding, while host,
absent/malformed route and legacy-forward fallbacks retain their existing
semantics. No route or application state is rewritten.

The existing Ubuntu/macOS Bridge bootstrap packets require all 28 cases and
reports without skips within the unchanged eight-minute budget. Prepare
CPython 3.11.18 before offline execution and pass the managed store through
`UV_PYTHON_INSTALL_DIR` when the test runner isolates home directories.
`test_forwarded_route.py -k install_sh` retains the separate lifecycle
race/revalidation controls. These source fixtures are not installed-service,
live-delivery or whole-adoption acceptance.
