# Installation-Mode Governance

[Effort](README.md) · [Architecture](design.md) ·
[Phase 6 lifecycle note](phase-6-lifecycle.md) ·
[Normative install contract](../../../docs/install-contract.md#installation-mode-governance) ·
[Migration issue #1110](https://github.com/ThomasMichon/copilot-extensions/issues/1110)

## Status

**Specification only.** This document records rationale, rollout, acceptance,
and remaining implementation choices. It does not activate a plugin, migrate
state, change an installer, or claim that the governance resolver exists.
The exact policy, activation, tombstone, resolver, status-precedence, and
effective-mode contracts are normative only in
[`docs/install-contract.md`](../../../docs/install-contract.md#installation-mode-governance).

During this effort, namespaced installation and usage are clean-room-only.
Persistent development and production machines remain in legacy mode with no
namespaced activation, runtime, state, service, or migration. Inspection follows
the [Phase 8 diagnostic prerequisite](#phase-8-diagnostic-prerequisite).
The policy applies only to
runtime-bearing core plugin identities from the `copilot-extensions` suite.
Independent marketplaces may carry those identities for source-isolation proof;
payload-only plugins and unrelated plugins remain out of scope, including
plugins that expose tools or services.

## Phase 8 diagnostic prerequisite

This section is the single source for the effort's persistent-host diagnostic
restriction and its acceptance criteria. It does not change the normative
installation-mode contract or authorize namespaced use on persistent hosts.

Until the prerequisite is met, do not execute the known pointer-writing `status`
or `probe-legacy` resolution paths on persistent hosts, including doctor wrappers
that reach them. Inspect existing evidence without executing those paths;
exercise the diagnostic implementations only in disposable environments.

The source inventory for diagnostic recovery is:

- Python: [`_installation_context_mode_cli.py`](../../../libs/installation-context/_installation_context_mode_cli.py)
  owns `resolve_installation_mode` and `probe_legacy_entrypoint`. The current
  correction removes their advisory-pointer publication and the private
  `_publish_runtime_root_pointer` helper formerly defined in
  [`_installation_context_files.py`](../../../libs/installation-context/_installation_context_files.py).
- PowerShell: [`installation-context.ps1`](../../../libs/installation-context/installation-context.ps1)
  owns `Resolve-InstallationStatus`; the current correction removes the
  `status` branch's publication and the `Publish-RuntimeRootPointer` helper.
- No-Python POSIX: [`installation-context.sh`](../../../libs/installation-context/installation-context.sh)
  owns `run_status_action`; the current correction removes the `status`
  branch's publication and the `publish_runtime_root_pointer` helper.
- Derived copies: [`tools/sync-installation-context.py`](../../../tools/sync-installation-context.py)
  owns the `FILES`, `ADOPTERS`, `STANDALONE_PYTHON_ADOPTERS`, and `vendor_pairs()`
  inventories. They identify standalone payload copies under
  `plugins/<adopter>/scripts/installation-context/`, packaged Python copies
  under `plugins/<adopter>/src/<package>/`, and the standalone Manager copies
  under `worktree-manager/src/worktree_manager/`.

This is a source-inspection route, not permission to run a status/probe command
or the vendoring tool. Trace each doctor or `probe-legacy` wrapper to the
selected implementation and its transitive calls; a wrapper name or an
apparently read-only outer command does not exempt a call to these publishers.
The acceptance inventory must account for these copies and affected wrappers
before the restriction is lifted. Current source no longer publishing a pointer
does not prove that an installed copy has been updated or that every wrapper
is non-mutating. The separate merged-implementation and native-platform
acceptance requirements below still apply; older installed implementations
may continue to contain those publishers.

**Verified read-only** means all of the following evidence exists for the
implementation being invoked:

1. Regression tests exercise the actual `status`, `probe-legacy`, and affected
   doctor entry points in disposable fixtures, not only mocked resolver results.
   Cover canonical Python, PowerShell, no-Python POSIX, and their derived copies.
2. Before/after fixture manifests prove diagnostic calls do not create, replace,
   or modify installation/discovery pointers, policy, ownership receipts,
   activation records, runtime/state files or directories, or service/task
   registrations. Guard mutation entry points so an attempted publication,
   provisioning, or service ensure/start fails the test even if it would be
   idempotent. Existing discovery evidence and absent evidence are both covered.
3. Tests preserve the established result shape, reason/status precedence,
   missing/stale/foreign ownership refusal, and existing caller behavior.
   Explicit lifecycle publication is tested separately, never as a diagnostic
   side effect.
4. The fix is merged, and the effort journal links its implementation PR,
   covered entry-point/copy inventory, test commands, and passing Windows and
   native POSIX evidence. A report-only scan, successful status output, or a
   single-platform result does not satisfy this prerequisite.

After that evidence is recorded, the verified entry points may perform
read-only status/doctor inspection on persistent hosts. The namespaced
activation and usage restriction remains unchanged; passing this prerequisite
does not complete Phase 8 or the effort.

### Acceptance inventory

This inventory records source and execution evidence, not authorization to
invoke an older installed copy. The prerequisite remains open.

The per-copy native CLI acceptance now lives in
`libs/payload-invocation/tests/test_derived_diagnostic_cli.py`: the dynamic
vendoring inventory supplies every script path; each copy runs actual `status`
and `probe-legacy` twice in legacy/active and absent/retained-pointer fixtures.
Complete profile snapshots include bytes, directory membership, and modification
times after every call and host shutdown. Required CI retains a representative
four-case smoke; the explicit manual workflow documented in
[the testing guide](../../../docs/testing/the-turn-key-runner.md#derived-native-installation-diagnostics)
owns all-copy native acceptance. Final native Windows results and installed-copy
freshness remain separate open gates.

| Surface | Actual entry points and selected bytes | Evidence and remaining gate |
|---------|----------------------------------------|-----------------------------|
| Canonical diagnostic CLI | Python `status` / `probe-legacy`, PowerShell `Resolve-InstallationStatus`, POSIX `run_status_action` | [#6497](https://github.com/ThomasMichon/copilot-extensions/pull/6497) removes the publishers. `test_status_and_probe_cli_parity_and_read_only` runs both real commands with absent and retained pointer evidence and compares bytes and modification times. `test_diagnostic_api_never_enters_mutation` guards Python lifecycle mutation entry points in legacy and active-cell fixtures. |
| Native Windows implementation | Explicit Windows PowerShell 5.1 plus Windows Python | [#6518](https://github.com/ThomasMichon/copilot-extensions/pull/6518), [run 38391704358, job 115276823227](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38391704358/job/115276823227): the actual `Read-only diagnostics (Windows)` step passed, with 26 passed and three POSIX-only cases skipped. A green job with skipped diagnostic steps is not equivalent evidence. |
| Native POSIX implementation | Python and no-Python POSIX helper; local PowerShell parity is supplementary | #6497's [Linux guard job 115254466358](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38382376832/job/115254466358) executed installation-context smoke and vendoring checks. Local governance selection passed 127 tests. This does not establish native Windows behavior or installed-copy freshness. |
| Derived implementations | `vendor_pairs()` in `tools/sync-installation-context.py`: 11 standalone plugin helper trees, eight packaged Python trees, and Manager's packaged Python tree | `test_derived_diagnostic_api_read_only` executes all 20 Python copies with mutation tripwires and complete snapshots; local and [#6527's native Windows selection](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38400697289/job/115310816437) passed. The actual all-copy POSIX CLI matrix passed locally (44 native items). [#6645's native job 115729114342](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38526848012/job/115729114342) executed the four-case Agent Worktrees copy smoke and two named-argument transport cases. All-copy Windows CLI execution remains pending in the explicit manual workflow; byte-identical vendoring and representative smoke are not its acceptance proof. |
| Manager runtime inspection | `marketplace_cells_enabled` and `resolve_installed_plugin_command` in `worktree-manager/src/worktree_manager/agent_plugin_runtime.py`, loading Manager's own vendored primitive | `test_runtime_inspection_uses_real_read_only_primitive` exercises nine scenarios: missing/disabled policy, active namespaced selection over an incumbent legacy runtime, invalid/unsupported policy, unactivated legacy fallback, deactivation, stale activation, and maintenance. Each has absent/retained pointers and two cycles with snapshots after each wrapper. Mutation attempts are recorded before raising, so an existing wrapper's exception handling cannot hide an attempted write. All 18 cases passed locally. #6527's corrected-head native Windows selection covered the original two active-cell cases; the expanded selection still requires fresh native Windows evidence. |
| Agent Worktrees reconciliation | `_run_installation_mode_helper` and `resolve_runtime_installation` in `plugins/agent-worktrees/src/agent_worktrees/reconcile.py` invoke the selected plugin payload's real `probe-legacy` helper | `test_runtime_resolution_real_helper_read_only` exercises both wrappers with real child helpers, absent/retained pointers, retained legacy state, and snapshots after each wrapper. Its six scenarios cover missing/disabled/invalid/unsupported canonical policy, maintenance, and orphaned transfer; blocked cases must retain their actual refusal status. POSIX pins only the child account-directory lookup using synthetic account metadata before executing the unchanged CLI. All 12 cases passed locally. [#6546's exact-head native job 115706692559](https://github.com/ThomasMichon/copilot-extensions/actions/runs/38517226519/job/115706692559) covered the original eight reconciliation/publisher cases; fresh native Windows execution of the expanded selection remains required. This resolution step does not prove that the entire lifecycle reconciliation command is read-only. |
| Peer invocation governance | `_governance` in `libs/peer-launch/peer_launch.py`, including its packaged adopters, calls the selected primitive's `resolve_installation_mode` | `test_peer_governance_wrapper_read_only` executes the canonical wrapper and its eight packaged copies against their own real primitives. Allowed active and refused unactivated receipts, absent/retained pointers, mutation tripwires, and snapshots passed locally and in #6527's corrected-head native Windows selection. The later invocation may intentionally launch a process; do not classify that whole operation as a diagnostic merely because its governance check is read-only. |
| Persistent installed copies | The exact implementation each authorized consumer would invoke | Release-content and managed-update proof remain pending. Do not execute the restricted diagnostic paths to discover whether an old copy was updated. |

## Decision and rationale

Legacy, non-namespaced operation remains the implicit default. A user can opt
into namespaced installation globally and then experiment with an exact
source-derived marketplace or plugin. The policy remains one boolean decision;
shadow comparison is doctor-only, not a runtime mode.

The desired-mode file is
`~/.copilot-extensions/installation-mode.json`, where `~` is the canonical
operating-system account profile rather than ordinary `HOME`, Copilot home, or
a durable-home override. Repository config and payload content cannot authorize
activation. Test and explicit management-path injection is useful for fixtures
and repair, but is deliberately insufficient to turn a runtime namespaced.

Desired policy and actual ownership are separate because a file edit cannot
safely move durable state or stop live writers. A monotonic
`installation-activation.json` pins the actual root, environment, namespace
generation, and install generation. Removing the flag after activation
therefore requests deactivation; it never resurrects legacy operation.

Windows, native POSIX, and each WSL distribution are separate environments.
Receipts do not cross-validate and roots are not shared by path similarity.
This preserves the parity already established in the dependency-light
installation-context readers without inventing a Windows/WSL shared-home
contract.

## Legacy ownership and migration

Legacy state is safe to keep running but unsafe to claim automatically. Each
plugin declares an explicit path/service/task footprint probe in its
deploy/installation metadata. Missing probe declarations are treated as
possible legacy presence, not absence.

Migration writes a legacy-side `.installation-ownership.json` tombstone that
points back to the destination activation and generation. This makes transferred
legacy files visibly inert and attributable. A valid tombstone for another
marketplace cell does not prevent a new, distinct cell from activating; the new
cell simply has no claim on that footprint. A tombstone with missing,
unreadable, mismatched, or foreign activation evidence is an
`orphaned-transfer` and fails closed. Legacy must not resume merely because the
destination receipt disappeared.

The migration transaction holds two existing ownership boundaries at once:
the legacy plugin lock/lease and the destination cell install lock. Both remain
held across quiescence, state transfer, activation publication, and
verification. Failure to acquire either leaves legacy authoritative. Explicit
rollback publishes a later legacy/deactivated activation generation before
clearing the tombstone under both locks. Only cleanup may eventually remove
the activation record, after all companion evidence is cleared.

The intended migration sequence is:

1. enter applicable maintenance and acquire both locks;
2. inventory the declared legacy footprint and validate its ownership;
3. build and health-check the cell runtime without publishing activation;
4. drain legacy loops, refuse lease renewal, and stop legacy writers/services;
5. transfer or bind durable state and write the ownership tombstone;
6. publish the generation-pinned namespaced activation;
7. start and verify the namespaced runtime;
8. retain inert legacy and rollback evidence until explicit cleanup.

Any failure before publication leaves legacy authoritative. Any ambiguous
post-publication evidence fails closed for repair; it never guesses a root.

## Maintenance and active-machine surgery

Installation choice and machine activity are orthogonal. A parser-free
user-wide marker gates early bootstrap, while a strict sidecar records owner,
host, process, reason, entry time, and expected end. The same marker/sidecar pair
can be placed under one cell plugin root for scoped surgery.

Marker existence wins even when the sidecar cannot be parsed. Ownerless, dead,
or otherwise stale maintenance is reported and never automatically cleared.
Status and doctor inspection during maintenance follows the
[Phase 8 diagnostic prerequisite](#phase-8-diagnostic-prerequisite).
Mutation during maintenance
requires a management command's explicit authorization flag; an environment
variable or inherited process context is not authorization.

Hooks, installers, reconcilers, dispatchers, service ensure/start paths,
scheduled work, and long-running loops check maintenance before mutation.
Loops also revalidate the tombstone and activation/install generations at every
iteration boundary. Refusing lease renewal lets active work drain. A remote
dispatcher that cannot determine target maintenance state treats the target as
quiesced and does not provision.

The contract permits a future active machine to be taken out of rotation,
reached remotely, updated surgically, validated, and returned to service without
a concurrent bootstrap restoring the old runtime. That path is implemented and
validated only in disposable clean-room environments during this effort; it is
not exercised on persistent machines. Windows and WSL remain separate
environments because their policy and maintenance homes are independent.

## Normative rollout gates

No exemplar becomes operative until all of these are true:

- The shared resolver returns the exact install-contract result on PowerShell,
  Python, and no-Python POSIX fixtures, including stable reason codes and status
  precedence.
- Every legacy installer and bootstrap entrypoint for that exemplar invokes the
  tiny shared probe before mutation and refuses `namespaced-active`,
  `orphaned-transfer`, and maintenance.
- Activation compare-and-swap pins activation, namespace, and install
  generations; long-lived callers revalidate before mutation.
- The plugin declares a complete legacy path/service/task footprint.
- Migration and rollback tests hold both locks through transfer/publication and
  prove that a failed lock acquisition or generation check leaves no mixed
  writer state.
- Windows, native POSIX, and WSL environment-mismatch fixtures fail closed.

The gate applies first to the command-only exemplar, then independently to the
service-bearing exemplar. Passing it for one plugin does not make another
plugin's legacy entrypoints safe.

## Diagnostics

Doctor/status reports policy source and winning scope, including explicit false
versus default false; marketplace and plugin identity; exact environment;
desired and actual mode; authoritative root; maintenance scope/state; activation
and install generations; legacy probe/disposition; and the stable resolver
status/reason. The exact result shape and precedence are in the
[install contract](../../../docs/install-contract.md#resolver-result-and-precedence).

Doctor may calculate proposed roots, collisions, footprint ownership, and
receipt readiness while legacy remains authoritative. It does not stamp a
receipt or create a runtime. Unsupported future policy versions still permit
doctor and explicit repair, and an already-activated runtime continues from its
pinned actual root rather than being stranded.

## Rollout

Every rollout step that creates or operates a namespaced cell runs in a
disposable clean-room environment. Persistent machines remain legacy-only
throughout the effort, and no rollout step enrolls plugins outside the
runtime-bearing `copilot-extensions` core identity set.

1. Land this specification and the normative install-contract additions with no
   operative callers.
2. Add shared fixtures for policy precedence, unknown-field preservation,
   environment binding, tombstones, footprint probes, maintenance, resolver
   precedence, and generation revalidation.
3. Add read-only doctor output on Windows and POSIX.
4. Add the shared legacy bootstrap probe to every command-only exemplar
   entrypoint before allowing namespaced first install.
5. Prove new install, legacy migration-required, rollback, orphaned transfer,
   and maintenance behavior for the command-only exemplar.
6. Add the probe and two-lock/lease behavior to the service exemplar, then prove
   scoped maintenance and draining loops.
7. Generalize through the remaining rollout issues; only then make isolation
   inventory enforcement blocking and retire legacy wrappers.

No rollout step changes the absent-file default.

## Acceptance

- Absent policy and every implicit default select legacy exactly as before.
- Explicit global, marketplace, and plugin true/false values follow the
  documented precedence and diagnostics preserve explicit false.
- A clean true case creates one namespaced installation; unattributed or
  unprobed legacy state reports migration-required without a parallel runtime.
- A valid legacy tombstone for another cell permits a distinct cell, while an
  orphaned or foreign tombstone fails closed.
- Removing policy from an active cell reports deactivation-required and leaves
  the namespaced root pinned.
- Malformed policy blocks mutation; an unsupported future version blocks policy
  changes without stranding valid active runtime and repair.
- Activation CAS rejects changed namespace, install, or activation generations.
- Global and plugin-scoped maintenance block new work; stale maintenance is
  visible and is not auto-cleared.
- A remote target with unknown maintenance state is not provisioned.
- Windows and WSL receipts never validate each other.
- Two marketplaces carrying the same plugin can be migrated, run, rolled back,
  repaired, and cleaned independently.
- Persistent machines remain legacy-only and locally unused for namespaced
  operation throughout the effort.
- Payload-only plugins and unrelated plugin families never resolve or own an
  installation cell, regardless of their source marketplace or whether they
  expose tools or services.

## Open implementation choices

- Public CLI command names and output formatting for policy editing, migration,
  deactivation, cleanup, and maintenance.
- Platform-specific owner-liveness checks used to classify a maintenance
  sidecar as stale.

These choices do not alter binary desired policy, sticky actual mode, ownership
tombstones, two-lock migration, or fail-closed status precedence.
