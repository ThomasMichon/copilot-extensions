# Installation Context

Canonical, dependency-light management foundation for marketplace installation
cells. Mutation remains explicit and non-automatic:

The Python directory-lock primitive records native process birth where supported.
An admitting parent's death does not prove its installer descendants stopped:
normal acquisition remains fail-closed and names the supported recovery entry.
Explicit repair requires independent inactivity assessment for the owner and
its descendants before quarantining residue. New mutation/repair writers share
a short kernel-held guard that releases on death/reboot; it is not a lifetime
lease on those descendants. Live legacy owners and foreign/unknown owners are
not stolen. The Python recovery entry below also repairs compatible native-shell
directory receipts without changing their interpreter prerequisites.

The standalone `installation_context.py lock-inspect` and `lock-repair` actions
work even when normal command dispatch is blocked. They require the exact lock
path/kind/marketplace/plugin and bind repair to the inspection's
`expectedEvidence`. Original bytes remain under a unique sibling
`<lock>.recovery-<id>/lock`, with a prepared/completed `recovery.json`.
`--inactive-owner-evidence` is required for every repair, not only malformed
receipts. `--allow-incomplete` inspection adds a manual path for missing/malformed
owners, including an empty or invalid ownership token. Supplied scope fields
must still match, and a recorded live or foreign owner remains protected.
Clean owner release is rechecked under the mutation guard before a contender
reports stale residue. The evidence text is the authorized repairer's assertion, not automatic
proof. It cannot override a valid live/foreign/unknown owner or
unsafe/changed contents. See
[`recovering-operational-locks`](../../plugins/agent-conduct-guidance/skills/recovering-operational-locks/SKILL.md)
for authority and executable recipes. Never unlink permanent `.mutation-guard`
files. A coordination repair never proves an interrupted update succeeded or
its whole working set rolled back.

- `installation_context.py` provides the stdlib-only management/runtime API and
  CLI composition root; its sibling `_installation_context_*.py` fragments keep
  the canonical Python implementation componentized while the sync tool vendors
  the same self-contained file set into every consuming plugin. When an admitted
  bootstrap addresses the entrypoint through Windows `GLOBALROOT`, fragment reads
  preserve that lexical namespace instead of resolving it back through a DOS
  drive mapping. Ordinary paths retain physical resolution; on Windows their
  fragment reads use extended DOS/UNC spelling so deep retained paths remain
  readable. This does not admit an interpreter or bypass source, receipt or
  ownership validation.
- `installation-context.sh` plus `json-query.awk` provides a Bash bootstrap that
  does not require Python or `jq`. Read-only `status`, `deployment-status`,
  `probe-plugin-publication` and `probe-legacy` support stock macOS Bash 3.2;
  installation-management actions still require Bash 4.4+. Native dependencies
  include `awk`, `sh` and a SHA-256 command (`sha256sum`, `shasum`, or `openssl`).
  Physical-path resolution uses `realpath -m`, `readlink -fn` or the canonical
  shell fallback. Path captures preserve every trailing linefeed through
  comparisons, receipt roots, directory source identities and emitted JSON.
  Basename/dirname captures remove only their printer delimiter; dangling
  symlink targets use `readlink -n` without a delimiter.
  Directory-marketplace source lookup parses each catalog once,
  returning only hex-encoded candidate fields to the existing shell path checks.
  It still validates the entire JSON document, all inspected name fields and
  selected source fields; duplicate/ambiguous entries and containment violations
  remain refusals. No source identity or readiness result is cached.
  Unicode escape quads use portable length/hex checks, including on older
  `mawk` without regular-expression interval support; malformed escapes and
  unpaired surrogates remain errors.
  Decoded NUL stays distinguishable on awk implementations that drop NUL string
  bytes: hex queries preserve its `00`, while ordinary scalar/path queries and
  object keys refuse it instead of aliasing another name.
- `cold-first-use.ps1` is the opt-in, read-only Windows PowerShell entry for
  installed GitHub-source payloads at their default legacy root. Dispatch's
  fixed first-use recipe consumes it before foundation acquisition. It proves
  the standalone default by requiring absent installation-mode, cell,
  maintenance, legacy-ownership and runtime-deployment entries; it does not
  interpret an existing policy. Existing governance, an explicit context or
  another source form returns `supported: false`, leaving the full SDK and its
  interpreter prerequisites authoritative. Source declarations are read from
  every ordinary user/project settings location, checked for duplicate and
  case-conflicting keys in every object, and bound to the SDK's portable source
  fingerprint. Nullable source strings use the Python SDK's empty default;
  NUL-bearing source strings refuse before acquisition. This
  bounded entry delegates non-ASCII property names, over-deep documents and
  token-heavy settings to the full SDK; Unicode source-ref values are retained.
  Framework `__type` metadata also stays with the full SDK: the XML mapping
  otherwise hides its leading key from duplicate-property inspection.
  Its syntax fence rejects the Framework reader's trailing-document,
  trailing-comma and non-JSON-number extensions. Stock
  .NET JSON reading and hashing require neither Python, UV, compilation nor
  acquisition. The entry creates no state or process and does not authorize
  publication: the ordinary Python SDK revalidates the accepted request before
  installer execution. Only Dispatch currently vendors this optional entry.
  Vendoring refuses an optional adopter absent from the full-SDK roster before
  writing any files.
- `installation-context.ps1` is a thin PowerShell 5.1+/pwsh adapter to the
  same stdlib-only Python SDK. Setup can pass its prepared interpreter through
  `COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON`, an absolute executable path inherited
  only by its child processes. The shared `shell-caller-owned.ps1` also accepts
  an explicit `-Python` argument, which takes precedence. An invalid, missing or
  unsupported explicit selection fails without trying ambient Python.
  When no selection is supplied, a payload opts into owned resolution by
  shipping `scripts/resolve-bootstrap-python.ps1`, which exposes
  `Resolve-PayloadBootstrapPython`. The owning resolver can carry an already
  completed application environment as an offline handoff or inspect its
  prepared declared toolchain. A resolver declaring `InstallationRequest`
  receives the original packet so explicit context/root arguments retain
  precedence over ambient selection for context-addressed actions. Context-free
  actions do not inherit an unrelated context. This does not establish SDK admission.
  This lookup shares the caller's
  remaining deadline and launches the returned executable directly; it does not
  put uv between the original caller and its worker. Such adopters must ship
  their resolver and provider together and establish the handoff or declaration
  through their explicit installation owner. Bootstrap selection does not
  replace SDK installation/context admission. A `bootstrap-python-version.txt`
  request alone is inert data for its own consumer, not resolver adoption.
  Invocation's `bootstrapLauncher: "uv"` provides another adoption path:
  its generated `bootstrap-python-launcher.txt` sidecar selects the packaged
  `_bootstrap_python/select.ps1` adapter to the existing uv provider and native
  capture owner. The transport applies its remaining deadline and keeps its
  original direct worker parent. Missing generated support, uv or the declared
  prepared interpreter fails without PATH-Python fallback or acquisition.
  Payloads without resolver adoption retain the
  compatibility requirement: Python 3.10+ as the first `python` application on
  PATH. Bridge's Windows entry retains its specialized owned resolution;
  POSIX installation-context shell behavior is unchanged.
  The adapter does not acquire
  an interpreter, verify its publisher or compile native types. It runs Python
  with isolated startup and no site initialization, using an encoded request
  over its private input pipe rather than putting data in native argv. This
  preserves quoting and large in-memory requests on Windows PowerShell 5.
  The existing PowerShell
  parameter, generation, default-home and rooted-path contracts are retained;
  `%NAME%` expansion happens once at raw adapter-input/declaration intake,
  not during canonical path resolution. Already normalized paths, receipt
  paths and literal tokens produced by an expansion are never expanded again;
  ordinary Python callers retain literal path semantics. For `resolve` and
  the four mode actions, `PayloadRoot` is raw when an explicit or inherited
  context pointer is present, and shell-normalized otherwise.
  The isolated worker also expands an inherited `COPILOT_PLUGIN_ROOT` only
  when the shell did not already normalize it; non-absolute raw values remain
  untouched for strict SDK refusal.
  A required missing path retains the PowerShell `Path does not exist`
  diagnostic. Ordinary Python, optional-path and permission/other resolution
  diagnostics remain unchanged.
  Windows physical-path comparisons equate ordinary and extended DOS/UNC
  spellings without removing extended prefixes from I/O paths. Different
  roots remain distinct; device-prefix spellings are not rewritten.
  Receipt identity, fully-qualified path admission, locking, atomic publication
  and cleanup remain owned by the shared Python implementation.
  Only `resolve`, `validate` and the four mode actions may select an ambient
  receipt. Activation, snapshot and slot management retain their explicit
  `-Context` requirement even when `COPILOT_EXTENSIONS_CONTEXT` is present.
  Its private worker uses the canonical agent-procutil source-only lifecycle
  archive, generated by the existing archive builder and shipped beside the
  script. No application work begins before the original shell acknowledges
  lifetime custody. On Windows the worker verifies the inherited input pipe's
  kernel server identity and the caller's pinned birth, transfers the continuing
  kill-on-close Job handle to the shell, and supports ordinary PATH venv
  launchers without interpreter attestation. The shell adopts that handle with
  stock .NET and pins the actual worker before acknowledgement. Linux/macOS
  use the shared caller-owned session/group and private lifetime-pipe boundary.
  The shared [shell-lifetime adapter](../agent-procutil/README.md) owns
  pre-adoption abort reclamation and leader-death-resistant pipe cleanup.
  Original caller death or pipeline cancellation retires the callback scope;
  ordinary callback completion also retires remaining descendants before
  captured output is accepted. Missing completion or unconfirmed retirement is
  an error, not a successful status. POSIX completion requires a separate
  callback-return witness matching the reaped child's status; an abrupt
  `os._exit(0)` cannot attest a successful callback. Each shipped adapter's
  synchronous worker is counted as caller-contained in the lifecycle census,
  not a separately leased resident daemon. The co-located
  `shell-caller-owned.ps1` owns this stock-.NET transport for the SDK and the
  cell installer, with explicit UTF-8 producer and decoder settings. Its optional
  application deadline starts before worker launch and covers request delivery,
  custody admission, callback I/O and capture waits; retirement retains the
  existing bounded cleanup and reports uncertainty rather than success.
  The SDK does not select an application deadline: its 30-second startup bound
  and existing action/lock deadlines remain unchanged.
  The original input stream is retained before closing its writer, because
  .NET Framework and Core differ on the disposed writer's `BaseStream`.
  Request-write failure retains the child's prerequisite diagnostic within
  the existing bounded cleanup, rather than reporting only a broken pipe.
  `status -WithContextValidation` (Python `status --with-context-validation`)
  requires explicit expected plugin and payload identities and adds the actual
  context validation result only for ready/deactivation-required namespaced
  installations. It never substitutes a status result for receipt validation.
- `legacy-entrypoint-probe.sh` and `legacy-entrypoint-probe.ps1` derive
  conservative legacy-footprint evidence from `payload-invocation.json` and
  gate installer/bootstrap mutation through the read-only `probe-legacy`
  decision. The PowerShell encoded decision child suppresses module-preparation
  progress so a programmatic probe does not emit CLIXML progress records.
  Ordinary diagnostics and nonzero refusal decisions are retained.
- `plugin-publication-probe.sh` and `plugin-publication-probe.ps1` compose the
  existing read-only `probe-plugin-publication` and `probe-legacy` decisions.
  Both publication and installation-mode admission must allow mutation of the
  same legacy root. They emit no success output, diagnose refusal on stderr
  and exit 3 without publishing, provisioning or installing an interpreter.
  The CodeSpaces/Logger/Pull Requests/Vault family and the
  Bridge/Dispatch/Containers/MCP/Budget Guidance bootstraps call this adapter
  before first stamping or drift-reconcile reaping, locking and dispatch.
  Machines uses it for legacy publication and probes its independently
  validated selected cell directly; context selection alone is not permission.
  Healthy current runtimes remain a read-only no-op; independent session hooks
  retain their separate invocation. An older helperless bootstrap retains
  standalone behavior only when its deployment policy is absent.
  Logger and the shared Pull Requests/SSH/Vault installed first-use wrappers also
  call this adapter before cold trace or provisioning-lock writes. Their
  [ready-only resolver probes](../versioned-runtime/README.md) retain healthy
  managed dispatch without granting cold publication. Vault's payload dispatcher
  instead probes publication against its independently validated selected cell
  or canonical legacy root; a legacy-only adapter never admits a namespaced cell.

On-demand stock-shell regressions use an actual Bash 3.2 interpreter selected by
`INSTALLATION_CONTEXT_BASH32` (or stock `/bin/bash` for bootstrap cases). They
cover cold and drift admission across bootstrap adopters, including Budget
Guidance without Python. Canonical deployment-adapter cases also exercise that
interpreter when explicitly selected. This is interpreter compatibility
coverage, not a substitute for native macOS platform qualification.

All three normalize marketplace source descriptors, derive source fingerprints
and marketplace ids, resolve payload provenance, compute the approved durable
layout, strictly validate receipts, and expose the same bounded `stamp` and
`activation-cas` mutations. They also expose immutable `snapshot-stamp` and
read-only `snapshot-validate` provenance actions plus read-only `status` and
`probe-legacy` actions for installation-mode governance. These diagnostics
never publish a `runtime-root` file; existing advisory files are left untouched.
Command discovery uses attributable catalogs or explicit lifecycle launchers,
not a status-query side effect. The Python `resolve_payload_source(...)` API
reuses installed-declaration, directory-catalog and selected legacy-snapshot
provenance resolution without reading installation policy, activation, cell
receipts or the cell tree. It returns
normalized source, fingerprint, marketplace identity, plugin identity, payload
root, and locator only; it does not prove runtime ownership, readiness, or select
an installation. An ambient installation-context pointer is deliberately outside
this source-only API's scope. Missing, conflicting, or unsupported provenance
raises `InstallationContextError`, never a guessed source. Explicit management
callers may supply a source descriptor. An explicit Copilot-home argument takes
precedence over `COPILOT_HOME`, which takes precedence over the account's
`.copilot` directory. Python, POSIX and PowerShell readers retain that same
selection. An inherited home must be absolute; it does not replace the required
marketplace declaration or relax conflicting-declaration checks. Per-source
venue installations must carry their actual isolated home when invoking their
payload's catalog and commands; the readers do not infer an installation home
from an arbitrary payload path.
`resolve_context(...)` composes the same
source resolver with its existing receipt and cell-ownership checks; those checks
remain mandatory when selecting or managing a cell. Catalog integration is a
separate consumer change, not implied by this API's presence.

Selected legacy snapshots may retain `snapshot-provenance.json` with schema
`copilot-extensions.legacy-snapshot-source` and a `resolution` captured
from the canonical read-only `resolve` operation at publication. All three
adapters require an ordinary sidecar under the selected `snapshots/<id>`, matching
ordinary `payload-dir` and `stamped-version` markers, the payload's plugin name,
and a re-normalized source whose record, fingerprint and marketplace id agree.
Version 1 requires `<id>` to equal the stamped package version. Version 2
separately binds string `snapshotId` and `payloadVersion` fields to that selected
directory and version marker, preserving SSH's timestamped immutable snapshot
IDs without changing package-version drift detection. Unsupported versions,
missing fields and array-shaped selection values are refused, not coerced.
The original publisher and declaration need not remain available. Captured cell
paths are documentary, not context receipts or management authority. This
evidence preserves source identity only: the live installation/environment owner,
mode, deployment policy and lifecycle custody still govern every mutation.
Namespaced snapshots retain their existing separate provenance contract.
The canonical installer engine owns legacy sidecar publication for Logger and
the shared Pull Requests/SSH/Vault wrapper producers. Producers explicitly name
their prepared candidate; the wrapper writer never infers a new source from the
previous `payload-dir`. Evidence is captured only in retained runtime snapshots,
never in an ordinary publisher payload. Stamps publish their wrapper before
changing redirects or replacing a selected fixed-name snapshot, so failed
wrapper publication preserves the prior selection and its source evidence.

`stamp` creates or
updates only `namespace.json` and `install.json`. `activation-cas` explicitly
publishes only `installation-activation.json` after pinning the caller-observed
namespace, install, and activation generations. The cross-runner actions do not
otherwise migrate legacy state, launch a runtime, or wire an automatic caller.
The Python module additionally exposes importable slot APIs. All three runners
provide equivalent `slot-provision`, `slot-validate`, `slot-complete`,
`slot-completion-validate`, `slot-cutover`, and `slot-release` CLI actions. Ownership publication
reserves a cell-local version slot. Completion publication immutably binds that
owned slot to strict build-completion evidence without activating it. Cutover
uses explicit receipt-generation and current-marker compare-and-swap
expectations to publish only cell-local runtime markers. Agent Machines and
Agent Index expose explicit installer adapter actions for the first four
transactions;
the Python API additionally exposes explicit `attribute_legacy_state(...)` and
`deactivate_installation(...)` helpers for the two-lock migration and rollback
paths, including monotonic deactivation records under `<plugin-root>/deactivations/`.
their normal install/bootstrap paths do not call them. The adapters bind the
selected snapshot to their exact payload root and version. Every mutation
requires an explicit `--context` / `-Context`; it never adopts an ambient
`COPILOT_EXTENSIONS_CONTEXT` as authorization.

Installation-context protocol JSON inputs use one strict language on every entry point: UTF-8 without BOM,
case-sensitive and non-duplicated object names, escaped control characters, and
string types for identity, path, payload-version, locator, and manifest fields.
Filesystem plugin ids are portable across both platforms, including rejection
of Windows device basenames.

The Python `read_deployment_manifest` compatibility reader also accepts the
single UTF-8 BOM emitted by existing PowerShell 5.1 deployment writers.
Lifecycle manifest reads use that reader without changing protocol receipts or
`read_json`'s strict language. Duplicate keys, invalid UTF-8 and malformed JSON
still refuse; digest evidence continues to describe the original file bytes.
The native `json-query.awk` reader's `string` mode returns a decoded string
without normalizing its bytes and refuses nonstrings or NUL before shell
capture. Its explicit `deployment-string` compatibility mode also accepts the
single legacy deployment BOM. Other modes retain the strict protocol language;
this scalar read is not installation or executable admission.

## CLI

All successful actions emit one JSON object. Ambiguous or mismatched evidence
writes an actionable error to stderr and exits nonzero.

### Explicit runtime publication custody (Python)

`runtime_publication_lease(**mode_arguments)` is an explicit management context
manager for an already selected namespaced installation. It requires an
explicit `context`, the existing payload/plugin/legacy-root resolution inputs
and canonical installation policy. It holds the existing genesis then install
locks; it does not create another lock namespace, choose runtime source, run an
installer or enable maintenance.

The yielded environment patch carries the context and a ticket selecting those
live owners. Pass it to the caller's existing installer process flow and wait
for that flow to finish before leaving the context manager.
`borrow_runtime_publication(**mode_arguments)` authenticates the owners without
acquiring or releasing them. Its returned lock handles are borrowed inspection
handles, never caller-owned locks to release. Durable management/publication
purpose binds the source, installation, context and receipt/activation
generations; both owners must have the exact tokens, same live local PID and
native process birth, and current valid governance. Linux custody uses the
kernel's boot/start identity and nonterminal process state; Windows uses a live
query/synchronization handle and its creation time. An exited but unreaped
process is not a live management owner. Unavailable native identity refuses
management admission before lock writes or refuses borrowing; the conservative
PID-existence probe used elsewhere is not publication authority.
A ticket alone, a stale or reused PID, another purpose or an invalid deployment
policy cannot authorize publication.

The Python-only `probe-management-publication` CLI action exposes the same
read-only borrower check with the usual mode-resolution arguments. Worktrees'
native installers call it only for an explicit management ticket, using the
caller's existing `-BootstrapPython` or `--runtime-publication-python`. Ordinary
standalone native installation gains no interpreter prerequisite. The backend
borrows the same locks through construction, retained candidate handover and
native helper callbacks; it never reacquires an outer manager's locks.
Publication adapters acquire namespace custody before any service cutover lock,
including ordinary standalone callers addressing the same cell. Nested
settlement retains that custody until cutover authority has been released;
a standalone waiter must not hold cutover while waiting for a manager's
namespace owners.
Manager/source-selection integration remains separate from this custody API.

The bounded `payload-invocation` portfolio contains T2 borrower/native-admission
regressions and explicit T3 real construction/callback tests. From the repository
root:

```text
python tools/run-plugin-tests.py payload-invocation --test-file tests/test_cell_management.py
python tools/run-plugin-tests.py payload-invocation --test-file tests/test_cell_publication_overlap.py
python tools/run-plugin-tests.py payload-invocation --allow-explicit-tiers --test-file tests/test_cell_management_install.py -k pwsh
```

For real construction select one native shell at a time (`pwsh`,
`powershell.exe` or `bash`) to retain the per-run wall limit.
These tests require that shell and `uv`, use synthetic installation cells, and
assert immutable completion/selection, native resolver publication, predecessor
preservation and continued ownership of the outer management locks.

PowerShell callers may opt into `status -WithContextValidation`, with both
`-ExpectedPluginId` and `-ExpectedPayloadRoot`. For an eligible namespaced
installation, the runner performs the independent context validation **after**
status resolution and adds its result as `contextValidation`. It does not reuse
the earlier validated receipt or skip any file, identity, policy, or ownership
checks. Optional `-ExpectedMarketplaceId` and `-ExpectedCellRoot` expectations
are forwarded to that same validation, including when status was resolved from
payload provenance rather than an explicit context pointer. A mismatch fails;
the composed result cannot silently validate another cell.
This lets a native caller retain separate status/generation comparisons
without starting a second SDK evaluation process.
Ordinary status JSON is unchanged; legacy and blocked statuses do not include
a validation result. The enabled option is refused on other actions;
an explicitly false switch, including a splatted value, behaves as omitted.

The Worktrees Windows dispatcher invokes this runner in a child script scope
of its existing host. Each invocation starts a fresh isolated Python evaluation
and rereads governance. Receipt-validation state, policy and readiness decisions
do not survive between the initial, pre-provision and post-provision checks.

### WSL guest identity

Direct WSL entry normally supplies the distribution name; SSH and supervised
entry may not. In a real WSL guest, a missing name now refuses explicitly
rather than becoming ordinary native POSIX identity. Native hosts and containers
ignore inherited WSL shell variables. Logical machine addresses remain owned
by the existing machine map, separate from distribution and host-default names.

Use `guest-status --distribution "Example Distro"` to inspect the current guest,
or, on Windows, compare that designated name with the current user's registered
WSL default. The requested name is a comparison only: it cannot supply missing
guest identity or authorize enrollment over an unregistered SSH entry.
Reports never select a different guest, alter the OS default or
rewrite existing runtime/worktree records. A guest cannot observe the Windows
host default through this API: `hostDefault.status` is honestly `unavailable`.

To make a guest recognizable without shell variables, invoke
`guest-register --distribution "Example Distro"` through its matching named
direct WSL entry. PowerShell uses `-Distribution`. This explicit enrollment
writes only the canonical OS profile's
`.copilot-extensions/guest-environment.json`, under a bounded lock, with
owner-only file creation. Its versioned schema binds the named distribution
to the OS machine-id and canonical account home, not an incumbent runtime owner.
All three runners read the same registration; repeated enrollment is idempotent.
Conflicting, linked, malformed, foreign-profile/guest and shared-writable
registrations refuse rather than being replaced. No automatic repair, distro
rename or data relocation is performed.

### Interrupted reservations

Slot provisioning first publishes `.runtime-slot-reservation.json`, with the
ownership identity fields, schema `copilot-extensions.runtime-slot-reservation`,
version 1, and a random non-negative signed-64-bit `generation`. Python and
PowerShell stage it in the hidden sibling before no-replace rename; Bash writes
it as the first final-slot entry. Successful ownership publication removes it.
An interruption before that publication is not an owned or completed runtime.

`slot-release` requires `--context`, `--durable-home`,
`--expected-marketplace-id`, `--expected-plugin-id`, `--runtime-version`,
`--reservation-root`, `--expected-reservation-generation`,
`--expected-reservation-sha256`, `--expected-namespace-generation`, and
`--expected-install-generation`. PowerShell uses the corresponding PascalCase
parameters. The root is the exact final slot or its digest-qualified hidden
sibling; the digest pins the caller-observed receipt bytes, not just its path.

Both receipt locks cover validation and deletion. Only a directory containing
exactly the matching reservation receipt can be released. Markerless, linked,
foreign, replaced, malformed, non-empty, completed, current, and LKG targets
are protected. Generation mismatch returns `status: revalidation-required`,
`released: false`; successful deletion returns `status: ready`,
`reason: runtime-slot-reservation-released`, `released: true`. Absent replay
returns `runtime-slot-reservation-absent` with `released: false`: it proves only
that nothing was deleted, never that an absent receipt was owned.

### Invocation examples

```powershell
.\installation-context.ps1 source-id `
  -SourceJson '{"source":"github","repo":"example/example-marketplace"}' `
  -MarketplaceKey example

.\installation-context.ps1 resolve `
  -PayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -CopilotHome $HOME\.copilot `
  -ProjectRoot C:\src\project

.\installation-context.ps1 validate `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedPayloadRoot $env:COPILOT_PLUGIN_ROOT

.\installation-context.ps1 stamp `
  -PayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -PluginId agent-example `
  -PayloadVersion 1.0.0 `
  -PayloadOrigin installed `
  -ExpectedNamespaceGeneration 0 `
  -ExpectedInstallGeneration 0

.\installation-context.ps1 activation-cas `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedNamespaceGeneration 1 `
  -ExpectedInstallGeneration 1 `
  -ExpectedActivationGeneration 0 `
  -ActivationMode namespaced `
  -ActivationState active `
  -LegacyDisposition absent `
  -LegacyProbeJson '{"declared":true,"result":"absent","checkedAt":null}'

.\installation-context.ps1 snapshot-stamp `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedNamespaceGeneration 1 `
  -ExpectedInstallGeneration 1 `
  -SnapshotId 1.0.0

.\installation-context.ps1 snapshot-validate `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -SnapshotId 1.0.0

.\installation-context.ps1 slot-provision `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedPayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -ExpectedPayloadVersion 1.0.0 `
  -SnapshotId 1.0.0 `
  -RuntimeVersion 1.0.0

.\installation-context.ps1 slot-validate `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedPayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -ExpectedPayloadVersion 1.0.0 `
  -SnapshotId 1.0.0 `
  -RuntimeVersion 1.0.0

.\installation-context.ps1 slot-complete `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedPayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -ExpectedPayloadVersion 1.0.0 `
  -SnapshotId 1.0.0 `
  -RuntimeVersion 1.0.0

.\installation-context.ps1 slot-completion-validate `
  -Context $env:COPILOT_EXTENSIONS_CONTEXT `
  -ExpectedMarketplaceId example--0123456789abcdef `
  -ExpectedPluginId agent-example `
  -ExpectedPayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -ExpectedPayloadVersion 1.0.0 `
  -SnapshotId 1.0.0 `
  -RuntimeVersion 1.0.0

.\installation-context.ps1 status `
  -PayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -PluginId agent-example `
  -LegacyRoot C:\Users\example\.agent-example `
  -LegacyProbeJson '{"declared":true,"result":"absent","checkedAt":null}'

.\installation-context.ps1 probe-legacy `
  -PayloadRoot $env:COPILOT_PLUGIN_ROOT `
  -PluginId agent-example `
  -LegacyRoot C:\Users\example\.agent-example
```

```bash
./installation-context.sh source-id \
  --source-json '{"source":"github","repo":"example/example-marketplace"}' \
  --marketplace-key example

./installation-context.sh resolve \
  --payload-root "$COPILOT_PLUGIN_ROOT" \
  --copilot-home "$HOME/.copilot" \
  --project-root /path/to/project

./installation-context.sh validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT"

./installation-context.sh stamp \
  --payload-root "$COPILOT_PLUGIN_ROOT" \
  --plugin-id agent-example \
  --payload-version 1.0.0 \
  --payload-origin installed \
  --expected-namespace-generation 0 \
  --expected-install-generation 0

./installation-context.sh activation-cas \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-namespace-generation 1 \
  --expected-install-generation 1 \
  --expected-activation-generation 0 \
  --activation-mode namespaced \
  --activation-state active \
  --legacy-disposition absent \
  --legacy-probe-json \
  '{"declared":true,"result":"absent","checkedAt":null}'

./installation-context.sh snapshot-stamp \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-namespace-generation 1 \
  --expected-install-generation 1 \
  --snapshot-id 1.0.0

./installation-context.sh snapshot-validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --snapshot-id 1.0.0

./installation-context.sh slot-provision \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

./installation-context.sh slot-validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

./installation-context.sh slot-complete \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

./installation-context.sh slot-completion-validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

./installation-context.sh status \
  --payload-root "$COPILOT_PLUGIN_ROOT" \
  --plugin-id agent-example \
  --legacy-root "$HOME/.agent-example" \
  --legacy-probe-json \
  '{"declared":true,"result":"absent","checkedAt":null}'

./installation-context.sh probe-legacy \
  --payload-root "$COPILOT_PLUGIN_ROOT" \
  --plugin-id agent-example \
  --legacy-root "$HOME/.agent-example"

python installation_context.py slot-provision \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

python installation_context.py slot-validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

python installation_context.py slot-complete \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0

python installation_context.py slot-completion-validate \
  --context "$COPILOT_EXTENSIONS_CONTEXT" \
  --expected-marketplace-id example--0123456789abcdef \
  --expected-plugin-id agent-example \
  --expected-payload-root "$COPILOT_PLUGIN_ROOT" \
  --expected-payload-version 1.0.0 \
  --snapshot-id 1.0.0 \
  --runtime-version 1.0.0
```

The Python CLI uses the same lowercase long options as the Bash entry point.
Callers that already have a private Python toolchain may import
`normalize_source`, `source_identity`, `resolve_context`, and
`validate_context_receipt` directly. Management callers may use
`stamp_context`; its two expected-generation arguments are mandatory. An
explicit management transaction may call `compare_and_swap_activation`; all
three expected-generation arguments and validated legacy probe evidence are
mandatory.
Snapshot producers may call `stamp_snapshot_provenance`; consumers may call
`validate_snapshot_provenance`. Both require explicit context, exact
marketplace/plugin identity, and a portable snapshot id. Publication additionally
requires both caller-observed receipt generations and an existing non-empty
snapshot directory beneath the canonical `snapshotsRoot`; it writes only the
sidecar. Validation requires non-sidecar snapshot content to remain present.
The sidecar is immutable, cell-local, and non-operative. It provides same-user
ownership consistency and stale-generation detection, not cryptographic
attestation of snapshot contents.
Management callers may use the cross-runner `slot-provision` action, or Python's
`provision_runtime_slot` API, to create one empty
`<versionsRoot>/<runtime-version>/` directory containing only
`.runtime-slot-ownership.json`. The transaction revalidates the context and
snapshot provenance while holding the marketplace genesis lock and plugin
installation lock. Existing slots are reusable only when their immutable marker
exactly matches the requested marketplace, plugin, source, runtime version,
snapshot provenance bytes, receipt paths, and pinned generations. Markerless,
malformed, copied, linked, stale, or conflicting slots fail without replacement. `slot-validate`
and `validate_runtime_slot_ownership` perform the same read-only validation.
Optional expected-payload-root/version arguments additionally bind the selected
snapshot sidecar to the invoking payload; exemplar installer adapters require
both.
Creating a new slot requires the snapshot generations and payload to match the
current active receipts. Once published, an owned slot remains attributable
when those receipts advance for later updates: its marker must still match its
immutable snapshot sidecar and stable cell identity, and current generations
may not regress below the pinned values.
Python and PowerShell publication prepare a reserved
`<versionsRoot-parent>/.runtime-slot-<slot-digest>-<nonce>` sibling outside
`versionsRoot` and use an OS-native atomic no-replace directory rename. An interruption
that bypasses in-process cleanup can leave such a hidden sibling; it is inert,
lies outside canonical runtime-slot enumeration, and requires explicit later
reconciliation rather than automatic deletion. Bash uses atomic final-slot
`mkdir` reservation followed by no-replace hard-link publication of the
ownership marker from a temporary file inside the reserved slot. An ordinary
in-process failure removes its still-empty reservation; an interruption between
those operations leaves a visible markerless slot that every runner preserves
and rejects until a later explicit repair/release transaction.
Neither action writes completion markers, current/LKG markers, activation
receipts, launchers, services, state, or tombstones. The parity-proven primitive
is deliberately not an adoption surface until an installer or bootstrap
explicitly wires it. Results expose
`namespaceState`, `installState`, and `slotEmpty`; `ready` means attributable
ownership, not an active or complete runtime. Runtime versions cannot be
reassigned to another snapshot, and this foundation intentionally provides no
automatic repair, release, or deletion of conflicting slots.

After a build has populated an owned slot, its producer writes
`<slot>/.install-complete.json`. Completion publication accepts that evidence
only as an ordinary non-link file containing exactly `version`, `completed_at`,
`pid`, and `payload_hash`. The version must equal the runtime version,
`completed_at` must be a valid second-precision UTC RFC3339 timestamp, `pid`
must be a JSON integer from `0` through `9223372036854775807`, and
`payload_hash` must be lowercase 64-hex equal to the independently computed
snapshot content digest. Booleans, fractions, exponent-form numbers, negative
values, and overflow values are rejected. Malformed evidence is preserved and
rejected.

The snapshot content digest is SHA-256 over a deterministic record stream.
Runners recursively walk `snapshotRoot` without following links or reparse
points, reject every entry that is not a regular file or directory, include
dotfiles, normalize relative paths to `/`, and order records by the UTF-8 path
bytes. The root `snapshot-provenance.json` sidecar is the only excluded entry;
a file with that name below a subdirectory remains content. Each regular file
contributes exactly
`F\0<UTF-8 relative path>\0<lowercase file SHA-256>\n`. Empty directories do
not contribute. A link, reparse point, device, pipe, socket, or other
non-regular entry fails closed.

Hashing is bounded to 100,000 non-root entries, a 4,096-byte UTF-8 relative
path, and 4,294,967,296 total regular-file bytes. Each boundary is inclusive.
Files and directories both count as entries. The excluded root
`snapshot-provenance.json` still counts as an entry and toward the path and
regular-file byte limits; exclusion applies only to the digest record. Runners
use an O(n log n) ordinal/byte-key sort and never retain file contents merely to
sort them.

Each pass captures every directory's identity and mutation-relevant metadata
plus the exact child name/type manifest before hashing, then requires the same
tree state afterward. File reads separately require stable opened identity and
metadata. First publication calculates the desired digest and immediately
recalculates it before the atomic no-replace write; any add, remove, rename,
type change, directory replacement, or content change fails before a completion
marker can appear.

The Python path-based walker overlaps at most eight regular-file reads per
batch, preserving the caller's context in each worker. Every batch joins before
traversal advances or directory state is rechecked, including on failure.
This does not cache content proofs or relax any later validation.
Link/reparse rejection uses each boundary's captured native stat attributes,
without repeating separate path queries for the same observation.

`slot-complete` and Python's `complete_runtime_slot` API require explicit
context, marketplace/plugin identity, exact expected payload root/version,
snapshot id, and runtime version. Under the genesis and installation locks they
revalidate the current receipts, snapshot provenance, immutable slot ownership,
and snapshot contents. On first publication only, they capture one complete
strict build receipt, verify its payload hash against the snapshot content
digest, and then publish
`<slot>/.runtime-slot-completion.json` with schema
`copilot.extensions/runtime-slot-completion/v1`. The deterministic receipt binds
the source and installation identity, runtime root/version, snapshot provenance
digest and content digest, ownership-marker digest, historical build-receipt
path/digest, validated payload digest and pid, pinned receipt paths/generations,
and the build's own completion timestamp.

Publication is first-writer/no-replace and interruption-safe. Python and Bash
publish with a same-directory temporary file plus a no-replace hard link;
PowerShell uses a same-volume file move without overwrite. A matching existing
receipt is idempotent (`created: false`); malformed or conflicting receipts are
preserved and fail closed. `slot-completion-validate` and
`validate_runtime_slot_completion` are read-only. First publication requires
the current active snapshot and receipt generations, while historical
validation permits monotonic receipt advancement and rejects regression. Once
the immutable completion marker exists, validation and idempotent
`slot-complete` replay do not require, read, or compare the current
`.install-complete.json`; that legacy evidence is a one-time publication input.
Rewriting or removing it cannot invalidate a completed slot. Publication uses
the single captured receipt even if another process atomically replaces the
legacy file after capture, so replacement cannot poison the marker or make
post-publication validation depend on mutable evidence.
The immutable `.runtime-slot-completion.json` is stricter: its named file
identity and metadata must remain stable from open through parse. Concurrent
atomic replacement fails closed and the reader never replaces the observed
marker.
Completion results always report `activated: false` and `operative: false`.
They do not write `current-version`, `last-known-good`, activation, launcher,
service, state, or other lifecycle artifacts.

`slot-cutover` and Python's `cutover_runtime_slot` API require the same explicit
context, payload, snapshot, and runtime identity as completion plus exact
current namespace/install generations and exactly one current-marker
expectation: an exact runtime version or absence. Under the genesis and
installation locks they revalidate the current receipts and immutable target
completion, then re-read both runtime markers immediately before mutation.
Generation or current-marker drift returns `status: revalidation-required`
without mutation.

`last-known-good` follows the established versioned-runtime meaning: the last
version successfully selected by cutover, used only when `current-version`
cannot resolve. It is not a rollback pointer. Initial installation, update, and
explicit rollback therefore publish the target version to both markers; a
target already named by both markers is an idempotent no-op that preserves the
marker bytes.
Every marker is a strict ordinary,
non-link, single-version UTF-8 file and is atomically replaced under both
ownership locks. The transaction validates the published markers and reports
`activated: false` and `operative: false`; activation publication, launchers,
services, health qualification, repair/release, uninstall, and normal-flow
adoption remain separate lifecycle boundaries.
Read-only callers may import `resolve_installation_mode` and
`probe_legacy_entrypoint`. Their optional `os_profile`, `platform`,
`wsl_distro`, `current_time`, `host`, and `pid_is_live` arguments are explicit
test/diagnostic seams; they are not ambient authorization.

`deployment-status` (or Python `resolve_runtime_deployment`) adds a `deployment`
decision to that unchanged mode-resolution object. `probe-plugin-publication`
returns the same JSON, exiting 0 when deployment policy permits plugin-triggered
publication and 3 when it refuses. Malformed invocation remains exit 1.
This is only the deployment-policy conjunct, not permission to bypass mode
governance, command ownership, construction, activation or maintenance.

The policy is an ordinary, unlinked `runtime-deployment.json` file in the actual
runtime root already selected by mode governance. There is no deployment-policy
path override or environment-variable authorization. Its required fields are
`schema: "copilot-extensions.runtime-deployment"`, `version: 1`, a JSON boolean
`managed`, and `owner`. The owner's exact fields match the existing installation
tuple: `sourceFingerprint`, `pluginId`, `mode`, `runtimeRoot` and `environment`
(`platform`, `homeRealPath`, `wslDistro`). This is invocation/installation
ownership, not a runtime-artifact source selector or a new installation mode.
No copy of a policy may redirect the resolver to its recorded root.

The same owner-bound file optionally accepts `runtimeProfiles`, with
`allowSourceFallback` (a JSON boolean), `backend` (an explicit opaque
capability reference), and `downloadOrigins` (optional exact HTTPS origins).
`downloadOrigins` is an array of at most 256 ASCII origins, each at most 2048 characters;
it permits no userinfo, wildcard, query, fragment or path beyond a root slash.
DNS labels and hexadecimal IPv6 literals are validated; ports must be 1-65535.
Case, default port and root slash are normalized, entries sorted, and duplicates
refused. Missing/empty origins use configured-feed delegation for the current
metadata's exact, hash-locked files and bounded HTTPS redirects; operators need
not enumerate backing storage domains. A nonempty set restricts artifact
destinations to the index origin and those origins, and enters the existing
owner-bound and native acquisition policy identities. It never authorizes
another index or a public-feed fallback and is not published in a portable
release profile.
All three native deployment readers validate these
fields; malformed or self-authorizing fields, including an approvals map,
refuse rather than becoming defaults. Older readers safely refuse this
optional extension instead of ignoring a stricter policy.
Until a publication lifecycle consumes and enforces the selected profile,
even a valid explicit `runtimeProfiles` object holds ordinary publication with
`reason: "runtime-profile-consumer-required"`. A true empty object is valid
intent, not permission for a profile-unaware constructor to ignore that intent.
No current native engine constructor is enabled by this reader.
The hold also applies to explicit management leases and borrowed custody,
including a live ticket acquired before profile settings were added. The
managed-only exception remains available when `runtimeProfiles` is absent.

Python `resolve_runtime_profile_policy` and the stdlib-only Python CLI action
`runtime-profile-policy` resolve that input through the existing source,
installation-mode and deployment readers. With no policy file, a resolved fresh
installation prefers artifact mode, permits governed source fallback and selects
CPU. A retained capability remains selected; an unprofiled existing runtime
requires an explicit migration choice. The API accepts `backend`,
`retained_backend` and `existing_installation`; the CLI exposes the corresponding
`--backend`, `--retained-backend` and `--existing-installation` arguments.
An explicit choice conflicting with the installation-owned backend refuses.
No device discovery implicitly selects an accelerator.

The returned `runtimeProfiles` object contains readiness, the existing owner,
effective selection intent and a `policyId` over that owner, intent, managed
flag and publication hold. Equivalent JSON formatting does not change it; a changed effective policy
or installation does. This is a policy invalidation input, not a reusable
admission receipt. The identity also binds profile presence, so adding an empty
profile object changes the management-publication policy even when plugin
publication was already held by `managed: true`. It is not a whole-record
approval. Unresolved provenance, pending mode
activation and invalid policy return blocked intent, never a CPU default.
Pending activation includes mode resolution reporting `status: "ready"` with
`reason: "activation-required"`; it does not resolve a legacy-root profile.
The CLI exits 1 for blocked or malformed input. Resolution writes no state and
does not clear `deployment.allowPluginPublication`, select or authenticate a
source release, approve a profile, qualify a feed/device, resolve/download a
closure, construct or activate a runtime. Native consumers must compose those
independent gates; this API does not enable them.

Missing policy retains standalone behavior; matching `managed: false` without
profile settings explicitly permits standalone publication. Matching `managed: true` refuses plugin
publication, with an explicit-management recovery action. Unreadable, malformed,
unsupported, linked or foreign policy refuses publication with an explicit
diagnostic instead of becoming a standalone default. Healthy installed
execution does not require publication permission. These helpers are read-only:
they never install, update a redirect, create policy or authorize an explicit
management lifecycle. Publication-path callers opt into the decision separately.

`status` emits a complete
`copilot-extensions.installation-resolution` object and exits 0 whenever a
diagnostic result can be constructed, including invalid or blocked on-disk
state. `probe-legacy` emits the same object plus `allowMutation` and
`probeReason`; it exits 0 when legacy mutation is allowed, 3 when governance
refuses it, and 1 for malformed invocation input or failure to construct the
diagnostic result. Invalid invocation-supplied legacy probe JSON is exit 1.

Both actions require an absolute legacy root. Legacy probe evidence has the
shape
`{"declared":bool,"result":"absent|present|unknown","checkedAt":string|null}`;
missing evidence defaults to undeclared/unknown. `--policy-path` /
`-PolicyPath` evaluates an alternate file for diagnostics only. The canonical
operating-system-profile path remains the sole policy authority, so an injected
true value cannot authorize namespaced activation and cannot strand an already
valid active namespaced runtime.

The governance boundary is intentionally non-automatic. A clean authoritative
namespaced request reports `activation-required`, while `probe-legacy` refuses
with `namespaced-requested`; only an explicit `activation-cas` transaction may
publish actual mode. Present, unknown, or undeclared legacy evidence reports
`migration-required`, and legacy remains authoritative until a later migration
transaction publishes both activation and its matching tombstone.

Cell genesis and plugin installation mutations use the same directory-lock
protocol on every platform. Each lock contains a strict `owner.json` naming the
marketplace, plugin when applicable, host, process, and random ownership token.
A live same-host owner is waited out briefly. Dead, cross-host, ownerless, or
malformed ownership fails closed and requires explicit repair; automatic stale
reclamation is forbidden because a pathname-only takeover cannot fence a newer
lock incarnation.
Receipt replacement is same-directory and atomic, and the lock token is
revalidated immediately before replacement. Existing receipt updates compare
the caller-observed namespace and install generations while holding their
respective locks; stale writers must resolve again. Generations are positive
signed 64-bit integers on every implementation. CLI expectations use unsigned
ASCII decimal syntax and normalize leading zeroes before comparison. Mutation
fails before replacement when the next generation cannot be represented
portably.

Activation CAS acquires the marketplace genesis lock and then the plugin
installation lock, revalidates both context receipts while both are held, and
replaces the activation receipt only when all three observed generations still
match. The stable lock order avoids inverse-order deadlocks. A generation
mismatch returns `revalidation-required` with exit 0 and no replacement, so
callers must inspect `status` and `activationChanged` rather than treating a
zero exit as proof of publication. Publication also requires active namespace
and install receipts. Malformed, overflowed, or foreign-environment activation
receipts fail closed and are not overwritten.

`ProjectRoot` / `--project-root` is explicit; resolution never guesses project
settings from the current directory. `COPILOT_EXTENSIONS_CONTEXT` is only a
pointer to `install.json`, not proof. `COPILOT_PLUGIN_ROOT`, when present, is
validated and never rewritten. Context, payload, Copilot-home, durable-home, and
expected-root arguments are absolute (fully qualified on Windows; drive-relative
and root-relative spellings are rejected); a caller may make only its explicit
project root relative to its launch directory.

Installed-payload resolution reads user settings plus every recognized native
and Claude project settings file and fails when the same weak marketplace key
declares distinct sources. Directory resolution recognizes every supported
marketplace-manifest location and honors relative `metadata.pluginRoot`.

Portable source-identity constants live in
`fixtures/source-identities.json`. The record is field ordered, LF terminated,
UTF-8 without BOM, and length prefixes every value, including `version:1:1`.
The test suite runs the same vectors and behavioral cases through PowerShell,
Python, and the no-Python POSIX bootstrap.

`python tools/sync-installation-context.py` vendors byte-identical resolver
copies into the Phase 3 adopters and the legacy-entrypoint callers into the two
exemplar payloads. No exemplar installer or bootstrap calls `activation-cas`;
the existing callers only protect legacy mutation and do not activate a
namespaced root.

Later slices still own normal-flow runtime-root cutover adoption, explicit
historical rollback selection, activation,
health qualification, tombstone writing, migration, rollback/uninstall enforcement,
payload-invocation schema changes, repair/release, and operative dual-cell
exemplars.
