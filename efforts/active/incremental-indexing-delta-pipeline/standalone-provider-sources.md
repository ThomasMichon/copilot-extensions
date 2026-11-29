# Standalone External-Provider Source Admission

Parent: [Incremental Indexing Delta Pipeline](README.md#plan).
Claim: [#15037](https://github.com/ThomasMichon/copilot-extensions/issues/15037).
Status: reviewed source, normal publication and separate consumer qualification
are recorded; production migration remains outside this bounded slice.

## Purpose and ownership

Let the independently packaged host run an explicitly selected external source
through the existing manifest/CLI provider contract. This closes the
[external-content-domain-providers](../../../visions/plugins/agent-index/README.md#external-content-domain-providers)
and
[reusable-engine-extension-seam](../../../visions/plugins/agent-index/README.md#reusable-engine-extension-seam)
vision items without introducing a second engine or service.

The [standalone-service effort](../agent-index-standalone-service/README.md)
and #5768 retain package, lifecycle, canary, data and rollout ownership.
This bounded contribution changes source admission and compatibility only.
Gateway, credentials, provider packaging, model/query policy, data migration,
activation and operational rollback remain with their existing owners.
It neither waits for nor claims completion of all #5768 work.

## Initial gap

`services/index` strictly accepts Git and GitHub sources. The core already
accepts explicitly configured source types and resolves connector factories
through one registry, but an unfamiliar type alone does not enforce external
selection. A built-in name can still choose a built-in factory. The fresh
default-worker discovery fix in #15028 establishes registry initialization;
it does not supply an external-only source declaration or mixed-version
admission.

The host's existing core loader checks explicit source-mode support.
Its isolated installed-core probe also verifies import identity, but neither
currently establishes external-only semantics. The isolated probe is currently
used by deployment, not every start/serve path. These are implementation gaps,
not evidence that arbitrary selected runtimes are compatible.

## Proposed strict source form

Extend `HostConfig` schema 1 with an explicit source entry:

```json
{
  "name": "example:documents",
  "type": "provider"
}
```

`type: provider` is mandatory for this form. `name` is the complete existing
source identity used to resolve the manifest-owned exact name or longest
hierarchical prefix; it is not rewritten into a new `provider:` namespace.
Require a nonempty name under the existing source-name rules. Retain all
existing strict Git/GitHub validation and defaults.

Only `name` and `type` are accepted in a provider source entry. Reject unknown
keys and the built-in-specific `path`, `ref`, `remote`, `auth` and
`trust_domain` fields rather than silently ignoring them. Provider executable,
authentication and deployment configuration stay in the existing provider
contract; this does not add another credential route.

Project the form through the existing explicit-corpus environment and existing
`SourceSpec.type` field. Do not add a default dataclass field, normalize old
declarations or otherwise change serialized Git/GitHub source/account hashes.
An explicit provider declaration has its own deliberate typed scope; it does
not automatically adopt or migrate retained state from a differently typed
legacy source. Existing corpus/migration ownership is unchanged.

Pure `--help` and `config` remain lightweight and side-effect free: no core or
native-store import, provider execution, manifest scan or runtime construction.
A valid config report establishes syntax, not installed-runtime compatibility
or provider availability.

## Positive external selection

Use the existing additive connector registry. Preserve ordinary exact/longest
prefix dispatch and built-in collision ownership; do not clear, duplicate or
hot-refresh the registry.

For `SourceSpec.type == "provider"`, resolve and require a manifest-backed
external factory **before invoking any factory**, including a built-in
constructor. A typed external factory in the current registry is a candidate
implementation; a second provider-selection registry is not.

A missing, invalid, unavailable or colliding selected manifest refuses that
source with a useful provider-specific error. It must not construct Git,
acquire built-in credentials, enumerate another source, run full-history
fallback, accept empty authoritative contents or advance a checkpoint.
All acquisition paths for this form, including hinted acquisition, enforce
the same requirement before effects.

An unrelated malformed/colliding manifest keeps the existing warning/skip
behavior and does not prevent an otherwise valid built-in or selected provider
from running. This distinguishes explicit source admission from optional
discovery and preserves the vision's additive startup behavior.

## Selected-runtime compatibility

Introduce the semantic capability `external-provider-source-v1`, independent
of package versions. It means the executing core and its default indexing
worker both enforce positive external selection for the proposed typed source.
Advertise support from the actual owning core/worker callables or their
immutable selected-runtime contract, not a mutable payload stamp.

Extend the existing host composition and installed-runtime verification seams.
For a configuration containing a provider source, verify the actual loaded
core and the isolated runtime selected for default-worker execution before
effectful service admission, store initialization, listener binding, worker
creation or source acquisition. Use the existing runtime selector and bounded
isolated probe; do not assume the host's interpreter and the eventual worker
interpreter are interchangeable. Keep core-side enforcement at execution as
well: an earlier check is not a permanent guarantee about a later selection.

Do not introduce a prerequisite CLI verb, policy RPC, universal handshake or
per-item compatibility subprocess. Resolve support for the selected immutable
generation and re-evaluate when that execution selection changes. Probe imports
must not execute a provider, instantiate native backends or contact a service.

Missing/invalid/unsupported capability or an import-identity mismatch gives a
specific pre-effect incompatibility error and supported recovery guidance.
There is no equivalent legacy fallback for an external-only requirement.
Configurations using only existing Git/GitHub forms retain their documented
legacy baseline instead of being rejected for missing optional support.

### Expand, migrate, retain

1. Expand the core first: positive factory selection, effect-side enforcement
   and actual-runtime support declaration, retaining all legacy forms.
2. Admit the host form conditionally against that support. Source changes may
   share a reviewed PR, but deployment is not assumed to be lockstep.
3. Keep old Git/GitHub forms and hashes. No legacy retirement is proposed.
   A selected-core rollback either still supports this semantic capability or
   refuses provider configurations before effects; never try a new form and
   replay an old source after failure.

This follows
[service-contract evolution](../../../docs/patterns/service-contract-evolution.md).
Existing immutable-slot, source-lock, checkpoint and lifecycle admission remain
authoritative; no deployment or retirement prerequisite is added to them.

## Plan and acceptance

- [x] Review the strict form, positive-selection rule and selected-runtime
      contract before implementation.
- [x] Implement core/worker enforcement and conditional host composition;
      preserve old source declarations, identities and ordinary dispatch.
- [x] Add focused pure controls to required CI for the changed contracts.
- [x] Qualify the actual host-config-to-default-worker fixture separately in the
      existing bounded native lane; record source, release and receiving proof
      distinctly without claiming a production migration.

### Validation matrix

| Boundary/control | Required outcome |
|---|---|
| Strict parser | Provider form projects exactly; missing type, unknown and irrelevant fields refuse; no core import, manifest scan or provider invocation |
| Existing config | Git/GitHub validation, serialized source/account hashes and environment restoration remain unchanged |
| Positive factory | A selected external factory runs; missing/invalid/colliding selection refuses before any built-in factory or credential/source operation |
| Optional discovery | An unrelated bad or overlapping manifest is skipped; valid built-ins and providers retain their existing behavior |
| Acquisition paths | Ordinary and hinted source selection enforce the same external-only requirement; failed admission preserves store/checkpoint state |
| Old host / new core | Existing accepted forms, defaults and effects remain equivalent; an old strict host rejects the new form |
| New host / old core or worker | Provider config refuses before service/store/listener/worker/source effects, while supported old forms still work |
| New host / new core and worker | Actual selected-runtime capability and import identity admit the intended fixture provider, not a package-version guess |
| Supported rollback / missing or invalid declaration | Compatible generation works; otherwise specific pre-effect refusal with no new-source or full-history replay |
| Isolated real composition | Parse a fixture `HostConfig`, project its environment and reach a fresh actual default CLI worker, manifest, provider process and participating store; substitute inference only |

Keep required CI to small actor-free contract cases. Native/process composition
remains explicitly opt-in, with finite process-tree containment and cleanup
evidence. Bound the isolated receiving fixture to 180 seconds, 3 GiB and one
CPU; do not expand it or substitute live credentials, providers, models or
services.

## Source, publication and receiving evidence

The conditional host implementation landed in
[#15047](https://github.com/ThomasMichon/copilot-extensions/pull/15047).
Normal publication made the compatible core `0.10.456-dev1` and standalone
`0.1.11-dev1` available together at Main
`80fb13a918dabcfcb6ec7d156e3402d9ef421e3a`.
The [source qualification journal](journal/2026/11.28%20external-provider-boundaries.md)
retains the independent pure, mixed-version and native-process controls.

A separate consumer qualified the exact published core in generated-vendor and
installed-library modes, then built the standalone package's complete sdist
through its normal release hooks. Its actual installed `HostConfig` and isolated
selected-core probe reached another fresh default worker, real manifest/provider,
native content/vector rows and a committed checkpoint with inference alone
substituted. The consumer's reviewed source adoption is complete; no operator
service installation or activation is inferred.

This closes #15037's source-contract matrix, not #5768, the larger incremental
pipeline or provider packaging, credentials, query/model policy and migration.

## See also

- [Parent validation](README.md#validation-plan)
- [Provider hint contract](external-provider-hints.md)
- [Standalone-service architecture](../agent-index-standalone-service/architecture.md)
