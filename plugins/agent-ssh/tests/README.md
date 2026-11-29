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
all 14 cases per addressed shell without skips on Linux, macOS and both Windows
hosts. Windows argument transport explicitly exercises Legacy native passing.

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
