# SSH command-entry qualification

`test_managed_command_gate.py` runs the real payload command, runtime resolver
and prepared-UV selector against an inert application in a fixture-owned venv.
No SSH client, listener, transport, service, credential or installed configuration
is used.

Prepare UV and managed CPython 3.10.20 through explicit setup, then run:

```text
tools/run-tests payload-invocation --test-file tests/test_ssh_ready_source.py --allow-explicit-tiers -k bash
```

Select `powershell` or `pwsh` for native Windows hosts. Missing prerequisites
skip locally and are not qualification. The path-gated native workflow requires
all 18 cases per addressed shell without skips on Linux, macOS and both Windows
hosts. On Windows the four archive-unavailable and zero-report cases run in the
shared `command-evidence-windows` matrix job so the remaining 14 keep the
admission job within its eight-minute limit. Windows argument transport
explicitly exercises Legacy native passing.

The workflow keeps command admission and POSIX metadata in the
`ssh-ready-admission-*` jobs. Early bootstrap, construction/feed and prepared
removal run in separate `ssh-installer-admission-*` jobs. Each retains the
eight-minute limit and every original selector and no-skip assertion; installer
qualification cannot consume the command packet's cleanup and evidence budget.

Each raw/materialized pair covers current, last-known-good and newest complete
slots, a namespaced root with spaces/quotes/Unicode, and missing UV, provider or
capture support. Successful cases run twice with exact application selection,
poisoned ambient commands/selectors, argument/stdin/stdout/stderr/cwd/root/context
and numeric-exit assertions. The native context evaluator still executes without
a Python bootstrap selection: each successful command performs one application
UV lookup. Missing support refuses before the application or installer runs.
Payload/runtime snapshots remain unchanged, and Bash's inherited application
and caller descriptors survive admission.

This packet qualifies foreground command admission, not full project
environment selection, durable UV distribution, readiness import isolation,
first-use provisioning or installed-host continuity. The existing first-use
driver and pinned/custom-root/nested-owner refusals retain their contracts.

`test_legacy_runtime_payload.py` exercises a packaged legacy stamp and explicit
update in disposable roots. The update case compares the payload-local launcher
with the installed shim, then runs the shim after the source has moved. The
direct preview disables self-provisioning and must preserve the fixture's SSH
configuration. Use `--allow-explicit-tiers` to include the installer case.

For the in-process cold/warm lookup measurement, run:

```text
tools/run-tests agent-ssh --test-file tests/test_legacy_runtime_payload.py -k module_resolution --junit-dir <report-dir>
```

The test records `cold_lookup_us` and the mean of 24 unchanged warm lookups
(`warm_lookup_mean_us`). It asserts one module hash for those 25 lookups,
no transport-tree walk, and fresh verification when the module bytes change.
These are lookup timings, not shell startup or installation timings.

## POSIX bootstrap metadata

```text
tools/run-tests payload-invocation --test-file tests/test_ssh_metadata_source.py --allow-explicit-tiers
```

The backend-free metadata packet reads raw and materialized hooks using poisoned
Python/UV commands and an inert driver. It distinguishes invoked-reader ownership
from the manifest-selected payload, exercises current markers, cold/stale actions,
holds, invalid documents, decoded newlines and atomic manifest replacement.
Each repeated current check performs two native field queries and no interpreter
or driver launch. The existing native workflow requires all 56 metadata controls
on Ubuntu and macOS, with 22 retained handoff/routing controls additionally on
Linux, without skips. Actual driver submission remains Linux/Bash-qualified;
macOS retains its existing refusal. These are isolated source controls, not
SSH connectivity, installed rollout or complete hook-latency qualification.

## Prepared-only removal

`tests/test_ssh_prepared_uninstall_source.py` in payload-invocation exposes the
shared native removal fixture without importing SSH application dependencies.
Run its raw, materialized and retained-prefix partitions separately:

```text
tools/run-tests payload-invocation --test-file tests/test_ssh_prepared_uninstall_source.py --allow-explicit-tiers -k "bash and never_uses_ambient_python and raw"
tools/run-tests payload-invocation --test-file tests/test_ssh_prepared_uninstall_source.py --allow-explicit-tiers -k "bash and never_uses_ambient_python and materialized"
tools/run-tests payload-invocation --test-file tests/test_ssh_prepared_uninstall_source.py --allow-explicit-tiers -k "bash and agent-ssh"
```

Use the native Windows host name instead of `bash` on Windows. The existing
native workflow requires all 30 cases per shell without skips: actual removal
from both legacy/versioned layouts, preview, missing UV/Python/provider,
an internal bootstrap, foreign ownership, active keepers, reconnect
configuration, harmless static SSH configuration and retained executable/
prefix/base-prefix exclusion. Real offline UV and prepared CPython 3.11.18
are required; poisoned ambient interpreters must never execute. Only private
fixture runtimes are removed; durable state and SSH configuration remain
unchanged. This is not installed-host removal or continuity qualification.

## Early standalone installer bootstrap

```text
tools/run-tests payload-invocation --test-file tests/test_codespaces_installer_bootstrap.py --allow-explicit-tiers -k "agent-ssh and bash and raw"
tools/run-tests payload-invocation --test-file tests/test_codespaces_installer_bootstrap.py --allow-explicit-tiers -k "agent-ssh and bash and materialized"
```

The shared packet and `test_installer_bootstrap.py` exercise the real SSH
source-identity adapters through offline UV and prepared CPython 3.11.18.
Each native SSH host requires all twenty-two cases without skips, including
repeated prepared selection, missing UV/request/Python, inert cold-UV setup,
actual install/stamp entry before source validation and acquisition-free
status refusal. Source-qualified stamp/status perform one UV selection across
initialization and repeated receipt assertions. A real stamp preserves the
bootstrap support closure and its provision entry executes after the fixture
checkout is renamed away, before application construction. Ambient Python/launcher commands are poisoned, inherited
selectors are hostile, helper arguments/stdin survive and fixture runtime
contents remain unchanged. Closed-wheel construction, network acquisition,
production installation and installed-host continuity are not qualified here.

## Application construction and dependency feeds

```text
tools/run-tests payload-invocation --test-file tests/test_ssh_installer_construction.py --allow-explicit-tiers -k bash
tools/run-tests payload-invocation --test-file tests/test_logger_installer_feed.py --allow-explicit-tiers -k "agent-ssh and bash"
```

The shared feed packet includes Logger compatibility controls; select the SSH
partition separately to retain the runner's storage bound. Raw/materialized
construction selects prepared application Python 3.11.18 independently of a
3.10.20 helper, retains caller selectors after construction, refuses missing
managed preparation and skips reused slots. The feed controls poison ambient
pip, retain the actual source CWD, and cover explicit UV/pip configuration,
relative site/config/working-directory inputs, invalid configuration, missing
reader support and reuse. The native workflow requires all 36 controls per
addressed shell without skips, plus two PowerShell environment-restoration
controls on `pwsh`. Local missing interpreters or shell hosts remain unqualified,
not passing. These offline controls do not perform production installation,
SSH configuration changes or installed-host continuity qualification.

## Prepared registry fallback

```text
tools/run-tests payload-invocation --test-file tests/test_ssh_installer_registry.py --allow-explicit-tiers -k "bash and raw"
tools/run-tests payload-invocation --test-file tests/test_ssh_installer_registry.py --allow-explicit-tiers -k "bash and materialized"
```

Select `powershell` or `pwsh` on native Windows. The path-gated workflow
requires all 28 controls per native shell without skips. Registry and
detached-snapshot controls run in a separate native job packet, retaining the
existing eight-minute job limit and every readiness control. Actual offline UV
and prepared CPython 3.11.18 read raw and materialized registries with BOM,
LF/CRLF, quoted Unicode YAML escapes, legacy repository keys, `srcroot`,
home expansion, plain paths/keys containing literal quotes, and an apostrophe
in the library name. Vendored/checkout
precedence and source-qualified refusal precede selection. Missing registry,
library, prepared interpreter, UV or reader closure and malformed input
retain optional common-checkout fallback without acquisition or ambient
Python. Caller environment, registry and runtime bytes remain unchanged.
Every Bash control retains caller descriptors 5-9 and EXIT-trap custody while
the registry worker runs without those inherited transaction descriptors.
Noisy `BASH_ENV`/`ENV` files remain set in the caller but are not executed by
registry capture children or included in the resolved path.
Reports measure the finite lookup rather than full installation latency.
The existing real checkout-stamp control additionally removes the fixture's
source trees and verifies all three reader assets in the detached snapshot.
These are source fixtures, not installed-host or SSH-continuity qualification.
