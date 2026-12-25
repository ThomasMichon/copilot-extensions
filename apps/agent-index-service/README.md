# agent-index-service

## Static type checking

The complete standalone source and fixture project (28 physical Python files)
is admitted to strict MyPy for the declared Python 3.10 target on both Linux
and Windows:

```console
python tools/typecheck.py service-index --prepare
python tools/typecheck.py service-index --strict
```

Its scoped `tools/typecheck-service-index-requirements.txt` is a flat SHA-256
lock for the checker and genuine third-party fixture imports. Preparation uses
the existing seven-day dependency-seasoning policy. Runtime-slot/process
collaborators have narrow protocols; validated release/configuration documents
and malformed fixture inputs retain explicit dynamic boundaries. This admission
does not qualify the independently pending core, native storage/backend,
fresh Linux installation, deployment or fleet enrollment.

`installation_id` is an optional explicit, persistent host-config identity.
When selected, it is projected as `AGENT_INDEX_NATIVE_INSTALLATION_ID` into the
hosted core and `/health`; ambient identity variables are never accepted as
configuration. Native identity does not grant plugin-cell startup or selection
authority; existing `AGENT_INDEX_INSTALLATION_ID` transaction checks remain
unchanged for plugin cells. Native
deployments that require identity-bound health must configure this scalar and
bind the same real identity at their Gateway. Absence preserves the legacy
unconfigured identity; null/empty/control-containing values are rejected.

For independently owned fresh state, the explicit host option
`store: {layout: source-aware-v1}` enables the core's
[cold source-aware layout](../../plugins/agent-index/docs/source-aware-store.md).
This is not legacy store adoption, data transfer or deployment/migration proof.

Optional source-authorized fleet hosting is documented in
[the core backend contract](../../plugins/agent-index/docs/fleet-backend.md).
An explicit `fleet.policy` host reference and `[fleet]` distribution extra
enable only the two signed-grant TLS routes; ordinary native hosting is
unchanged. Gateway CLI routing and live fleet enrollment remain separate gates.
Worker-local credential consumption is selected explicitly as described below.

## Task progress

On the hosted HTTP endpoint, `/health` advertises `task_progress_contract`.
Version 1 with `transport: poll` supports `GET /tasks/{task_id}` using the ID
from `POST /reindex`. Both the poll response and optional event stream expose
only the durable task ID, status, stage, percentage, attempt count, and last
update time. They never enqueue work or return provider details or errors.

When the same contract also advertises `stream_transport: sse`, use
`GET /tasks/{task_id}/events`. It emits the current snapshot and subsequent
changed snapshots as `task_progress` events, even when a separate worker
writes the progress. It may coalesce rapid updates. Streams end on terminal
state, host drain, service shutdown, or after one minute; a reconnect starts from a fresh
snapshot, not an event replay. Unknown tasks return `404`; passive, draining,
busy, or unavailable hosts return `503` before streaming starts.
Use polling if the host advertises version 1 without SSE. If it advertises
neither supported capability, detailed progress is unavailable.

## Generic offline Linux image context

`agent-index-service container prepare` creates a runnable, explicit Docker build
context. It does not build, pull, publish, enroll, activate or deploy anything:

```console
agent-index-service container prepare --descriptor <absolute-release.json> --expected-source-commit <trusted-40-character-revision> --third-party-lock <absolute-platform-lock.txt> --third-party-wheels <absolute-wheel-directory> --output <absent-absolute-context-directory> --base-image <approved-python-reference@sha256:digest> --python-version <exact-3.x.y> --platform <linux/amd64-or-linux/arm64> --glibc-version <exact-2.x>
```

The caller supplies the approved Python base **by immutable digest**, its exact
CPython/glibc versions and platform, the independently trusted release revision,
and a complete platform-specific third-party wheel closure acquired through the
operator's governed feed. No registry, package version or image is selected by
the preparer. The base must already provide `python`, stdlib venv and pip.
It must also provide the operating-system tools required by the selected source
connectors (for example Git for an actual Git-corpus ingestion proof). This
adapter does not install OS tools or silently replace a deficient approved base.
The build checks the asserted target against the base before installing wheels.
Only glibc Linux CPython images are admitted by this initial adapter.
Library callers use `container.ContainerTarget(python_version, platform,
glibc_version)` and `container.prepare_container_context(descriptor_path, *,
expected_source_commit, third_party_lock, third_party_wheels, output, base_image,
target, uid=10001, gid=10001, profile="native")`. The returned schema-1
`agent-index-service.container-context` result names the context, selected
revision/service version, contract digest, build argv and `prepared` versus
`already_prepared` status.

The first-party descriptor must name exactly `agent-index-service`, `agent-index`,
`agent-zdd`, `agent-procutil` and `agent-dropin-registry`. The native third-party
lock uses the same exact-pin/SHA-256 contract as candidate staging. Preparation
verifies wheel RECORDs, hashes, metadata, Python/platform tags and the complete
dependency closure, including `agent-index-service[native]` and core
`agent-index[store,server]`. Missing dependencies, direct URLs, incompatible
extras/versions/tags, duplicate artifacts and unpinned bases are errors.
Native third-party members have a bounded 256 MiB allowance for compiled store
libraries; first-party release members retain their 64 MiB limit. Both profiles
retain the 256 MiB total decompression, 512 MiB archive, 10,000-entry and 1 MiB
metadata/RECORD limits. Native admission does not relax hashes or RECORD checks.
Third-party lock environment markers are intentionally not supported: provide a
resolved lock for the explicit target. Third-party source builds are not allowed.
Kernel-dependent requirement markers need separate deployment admission and are
rejected rather than evaluated against the preparation host or guessed values.
The service image rejects the embedding-engine/torch/sentence-transformers
packages; a real warm engine remains an independently provisioned companion.

For an explicitly selected fleet image, use `--profile fleet` on **all three**
`release describe`, `release verify` and `container prepare` commands (or
`profile="fleet"` on their Python APIs). This uses a schema-2 release descriptor
with `profile: fleet` and exactly six first-party distributions: the five above
plus `fleet-manager`. The default remains the unchanged schema-1 native profile;
a descriptor cannot opt a native caller into fleet installation. Native candidate
staging does not accept fleet descriptors.

The fleet image selects `agent-index-service[fleet,native]`,
`agent-index[fleet,store,server]` and `fleet-manager[auth]`. Their declared extra
relationships, versions and complete transitive third-party auth closure must
verify before output is created. `fleet-manager` is never a third-party lock
entry, including in native images. The generated schema-2 context records the
fleet profile, binds its release descriptor/extras to the independently pinned
context digest, and extends the native installed probe with actual fleet
backend, HTTP, TLS and Gateway-auth module imports. No Gateway server is started
inside the index image. Profile selection does not enroll a principal, select a
provider, expose an API, provision a model, activate a release or grant deployment
authority; all runtime policy, TLS and credential inputs remain runtime-only.

The context is an immutable snapshot of selected wheels, normalized release/
install contracts, a stdlib pre-install byte-verification adapter, a native
probe, Dockerfile and allowlist `.dockerignore`. It never uses `COPY . .`,
copies sibling configs/credentials or imports code from wheels during
preparation. Original lock comments and host paths are not embedded. Repeating
preparation with identical inputs verifies and preserves the context; conflicting
or unrelated existing output is refused. Keep the prepared context immutable
between preparation and build. Hash integrity does not establish source
authenticity or replace the trusted controller's release-acquisition decision.

Run the returned `build_argv` through the installed trusted SDK, not bare
`docker build` against a mutable directory:

```console
agent-index-service container build --context <prepared-directory> --expected-contract-sha256 <independently-pinned-context-digest> --docker <absolute-docker-executable> --docker-context <selected-local-context>
```

The digest must come from the trusted preparation/controller result, never be
recomputed from possibly modified input immediately before building. It binds
**all** prepared files, including Dockerfile and `.dockerignore`. The external
builder validates and captures exact bytes in a private bounded tar before any
Docker subprocess starts; Docker consumes that snapshot on stdin, never the
original directory. The recipe takes only the non-secret `CONTEXT_SHA256` build
argument, avoiding a circular contract/recipe hash. Limits are 1 MiB manifest,
4,096 files, 512 MiB per file and 1 GiB aggregate tar. Same-content preparation
replay remains read-only; partial preparation cleanup is ownership-fenced and
reports the original failure plus cleanup uncertainty rather than deleting an
unproven output.

Library callers may use `verified_context_snapshot` or
`build_container_context(context, *, expected_contract_sha256, docker=None,
docker_context="default", docker_config=None, timeout_seconds=600.0)`.
An explicit Docker executable is preferred; otherwise the SDK resolves it once.
An explicitly selected Docker client config directory is never copied into the
tar or image. With no config override the client uses a fresh empty config
directory and the named default daemon context, not ambient host credentials.
The cached approved base must match the Linux target architecture. The SDK
does not accept arbitrary Docker flags, downstream URLs or headers.

The generated multi-stage build also verifies the context contract/actual bytes
before installation, installs all locked wheels with `--no-index`,
`--require-hashes`, `--only-binary` and `--no-deps`, and probes native imports,
versions, extras/dependency closure and the explicit-source compatibility seam.
All build RUN networking is disabled. There are no credential-bearing build
arguments, online fallback, package-manager config mounts or engine/model
downloads. Only the final-path venv and empty owned state directory reach the
runtime stage; build-wheel caches do not. The image runs numeric non-root
UID/GID 10001 by default (explicit positive overrides are supported).
The runtime image creates the selected numeric account, or configures that
existing UID's account, with `/var/lib/agent-index` as its writable passwd home.
An existing numeric group is reused; conflicting names or a linked home fail
the build rather than falling back to environment-only identity. Custom bases
must provide the standard `getent`, `groupadd`, `useradd`, `usermod`, and
`install` account tools. No host account or image outside this build is changed.
Docker clients are executed with canonical headless/owned process containment.
If a build fails, times out or is interrupted, terminating the client cannot
prove the external Docker daemon cancelled its work: the SDK reports an
**uncertain daemon outcome**, never a success or automatic cleanup claim.
Confirmed successful builds return the daemon-produced immutable image ID.

Runtime entry point is direct exec:
`/opt/agent-index/bin/python -I -m agent_index_service serve --config /etc/agent-index/host.yaml`.
Supply that config as a **read-only runtime mount**, not an image layer. Mount a
dedicated writable local state volume at `/var/lib/agent-index` with the selected
UID/GID ownership, and configure home/data/routing within it. Supply separate,
explicit corpus checkout paths. The selected numeric UID/GID must be able to
read config/source files and traverse their mounted directories; read-only
mounting does not override filesystem permissions. Keep any private host-side
parent directory private while granting access only to the intentionally mounted
input. Git connectors label indexed content by repository identity, including a
separate commit-source suffix; query filters use those indexed identities, not an
arbitrary configuration alias. Never mount the native host's live SQLite or
LanceDB into another writer. The image has no `EXPOSE` or public port mapping.
Native hosting keeps the API and external warm engine on loopback in the same
private execution namespace; an explicitly mounted fleet policy separately
selects the signed-grant TLS listener under the core backend contract.
A real engine's durable model cache belongs on an
independently managed volume. The image does not start/provision that engine.

Validate real queued synthetic ingestion, a mock-engine query, durable state
after restart and graceful termination. The test-only mock
must support both ingestion batch and query embedding without any lifecycle
or model-loading request. Seeded-store queries alone are not ingestion proof.
Gateway ingress, controller-issued source-token refresh, production data
migration and schema-safe rollback remain separate reviewed slices. The chosen
future target is the **new fleet-manager Gateway**; this adapter does not depend
on it or alter an older adopter Gateway.

A separately installable Python API/master-controller program, **not a Copilot
plugin and not `agent-index-engine`**. This first slice composes the existing
`agent_index` library's hosted API, native persistence, query coordination,
SQLite task queue, detached workers and zdd deployment. It does not require
Copilot, plugin discovery, a repository checkout or agent-worktrees when given
its explicit host configuration.

## Install and run

Install `agent-index-service[native]` from the selected release/package source.
The base dependency is the normal `agent-index` Python library. The `native`
extra adds that library's existing `store,server` extras; it does **not** install
torch or the embedding engine. There is no escaping uv path dependency to the
plugin tree. A source build needs the coordinator to provision the compatible
core library and its shared dependencies in a dedicated test/release environment.
The library must include `AGENT_INDEX_SOURCE_MODE` explicit-source support;
an older library is rejected rather than silently scanning adopted repositories.

```console
agent-index-service --help
agent-index-service --version
agent-index-service config --config /absolute/path/host.yaml
agent-index-service serve --config /absolute/path/host.yaml
agent-index-service status --config /absolute/path/host.yaml
agent-index-service deploy --config /absolute/path/host.yaml
```

Use native absolute paths on Windows. `start` is a foreground alias for `serve`,
not a detached supervisor. `deploy` delegates to the existing core zdd command:
passive successor, health gate, promotion/routing flip, read drain, worker
adoption and previous-instance retirement. The legacy `python -m agent_index`
successor/worker entry points remain intentional compatibility surfaces, running
from the **installed core in the same interpreter**. A PYTHONPATH-only checkout
cannot deploy: its `-I` successors cannot import that checkout, and the command
reports this before starting a cutover.
Explicit-source mode keeps successors in the current complete native interpreter
and bypasses legacy sibling server-venv discovery/foreground redispatch.

## Stage an immutable native candidate

This initial standalone **staging adapter supports Windows and Linux**. macOS
staging fails before subprocess launch because the implementation cannot yet
provide an equivalent owned-descendant cleanup authority there. Existing legacy
macOS host/client installation remains unchanged; it is not redirected through
this new adapter. Darwin parity is an explicit deferred lifecycle item, not a
claim that native compatibility is complete.

Its byte-identical versioned-runtime resource is delivered by the same canonical
build-only helper as the thin fleet client. Wheels/sdists remain independently
buildable, including after moving a service project into a nested directory.
This packaging reuse does not alter staging, activation or host configuration.

`stage` provisions a candidate but never selects it, starts a service or changes
the host configuration/data/routing. The install root must be an explicit
absolute dedicated directory, disjoint from the host home/data/routing, bundle,
tools and policy inputs. No default `~/.agent-index` installation is inferred.

```console
agent-index-service stage --config /absolute/host.yaml --install-root /absolute/service-runtime --descriptor /absolute/bundle/release.json --expected-source-commit <commit> --python /absolute/python --uv /absolute/uv --third-party-lock /absolute/native-lock.txt --uv-config /absolute/uv.toml
agent-index-service candidates --config /absolute/host.yaml --install-root /absolute/service-runtime
```

For a native CPU query candidate, use `--profile cpu-query` consistently with
`release describe`, `release verify`, and `stage`. The descriptor adds the
release's exact `agent-index-engine` wheel to the ordinary five-distribution
bundle. If the selected core wheel declares `agent-configuration-layers`,
include the matching first-party wheel in the descriptor; do not resolve it
from the third-party lock. The platform lock must pin the CPU-only torch and sentence-transformers
closure. The isolated candidate verifies those imports without loading models
or starting a server. A CPU query candidate must not replace a completed
candidate of the same version under the same install root. This profile
does not opt into GPU packages, select a runtime, or apply to container builds.

The platform-resolved third-party lock requires one exact `==` pin and one or
more SHA-256 hashes per requirement; no includes, VCS/editable/direct URLs,
environment markers, duplicate pins or replacements of bundled distributions.
Feed policy comes from the explicitly supplied operator-owned uv TOML, not a
hardcoded public registry. An offline wheelhouse is supported through that
policy.
Policy validation requires an explicit default index (`default-index`,
`index-url` or a `[[index]]` with `default = true`), or explicit
`offline = true` / `no-index = true`. An unrelated nonempty TOML table is not
admitted, because it would leave uv's built-in registry fallback active.
Build/probe environments use a minimal platform allowlist and only the
explicit Python/uv/runtime directories on PATH. Ambient tokens, proxies, CA
overrides, compiler flags and loader injections are not inherited. Additional
proxy/CA environment injection is not supported by this adapter; required
transport settings must be expressible in the supplied policy or staging fails.
The allowed platform environment is bound into the candidate identity.
The isolated probe checks dependency/extras closure, native imports,
package versions and the explicit-source core seam without contacting an engine.

Builds reserve the permanent `versions/<service-version>` path so POSIX venv
shebangs remain valid. Verified wheels are snapshotted and reverified, build
processes are bounded/owned, and canonical completion is published last. A
completed same-version identical request is idempotent; conflicting completed
or preexisting incomplete slots fail and remain inspectable. Failure cleanup
removes only the current transaction's proven-owned incomplete slot; unconfirmed
descendant cleanup preserves it.
Removable build output is cleaned even when teardown fails, with explicit
uncertainty if removal cannot complete. Receipt temporary files are created
exclusively with restrictive permissions before atomic publication. Invalid
lock/policy UTF-8 and preserved completed-slot receipt conflicts report their
specific cause without printing feed contents.

Windows staging requires strict owned Job termination and an empty-Job
confirmation before candidate deletion. Best-effort handle closure alone is
not accepted as proof that every descendant has exited; any teardown uncertainty
preserves the incomplete candidate and fails explicitly.
The child must also acquire its non-breakaway Job while still suspended.
Assignment failure never resumes it. Legacy process-helper callers retain their
existing breakaway behavior; staging explicitly selects the stricter mode.

`candidates` is read-only, including when the root does not exist. Completion
marker absence is reported as incomplete, including a crash after receipt
publication; a present marker with missing/invalid receipt is invalid. Completion
means **built and import-validated**, not passive service readiness or migration
safety. There is no active marker, stable launcher, autostart registration,
activation, rollback or pruning in this slice. Those operations require their
own reviewed readiness, queue/data-schema and retained-rollback gates.

## Explicit host configuration (schema 1)

```yaml
schema_version: 1
home: /absolute/service-home
# Optional absolute overrides; otherwise data=home/data and routing=home.
data: /absolute/service-data
routing: /absolute/service-routing
listener:
  host: 127.0.0.1
  port: 0
sources:
  - name: git:documents
    path: /absolute/documents-checkout
    ref: HEAD
  - name: github:owner/repo
    auth:
      account: selected-account
engine:
  host: 127.0.0.1
  port: 8421
  mode: external
  model: jinaai/jina-embeddings-v2-base-code
  device: cpu
limits:
  batch_size: 16
  stream_batch_size: 64
  indexer_nice: 10
```

Only `schema_version`, `home` and a nonempty `sources` list are required. The
example shows defaults for listener, engine and limits. Git sources require
an absolute `path`; GitHub sources name `github:owner/repo`. Optional `type`,
`auth.account` and `trust_domain` preserve core source metadata. Unknown keys,
duplicate YAML keys/source names, invalid paths, types, ports, limits and
non-local endpoints are errors. Empty sources are rejected because the current
core would otherwise synthesize an implicit `git` source.

For a second, 768-dimensional loopback embedding model, set `engine.prose`
with `model`, optional `port` (default 8422), optional `query_prefix` and
optional `max_seq_length`. The code and prose vector tables remain distinct.
The host never starts either external indexing engine. Native runtimes that
already contain a compatible `agent-index-engine`, `torch` and
`sentence-transformers` can opt in to `query: {mode: cpu-in-process}` to use
both model profiles for CPU-local queries without changing indexing placement.
An unsupported core or missing CPU runtime refuses startup rather than using
different models or querying the indexing engines. The default service image
does not include CPU inference dependencies; this configuration does not
change its governed package closure or authorize a store migration.

`config` validates without importing the hosted stack or creating directories.
Every operational command requires `--config`; there is no implicit read of
`~/.agent-index`, no repository grafting, no registry resolution and no ambient
plugin installation-cell selection. Core environment selections are scoped to
the operation and inherited by its children. Data, routing, run, logs, cache,
backups and local provider discovery are selected from this configuration,
not ambient `AGENT_INDEX_*` values. Treat the home/provider directory as
operator-owned, trusted state. Credentials remain external; account selection
uses the existing source connector behavior, not bundled secrets.

### Explicit external-provider sources

An external-only source uses exactly two fields:

```yaml
sources:
  - name: example:documents
    type: provider
```

`type: provider` is mandatory; the name is the existing complete source identity,
not a new namespace. The exact name `all` is reserved for unfiltered tasks and
is rejected; names such as `all:documents` remain valid.
`path`, `ref`, `auth`, `trust_domain`, `remote` and unknown
fields are rejected. The operator owns the manifest and executable under
`<home>/providers.d`; this form does not install a provider or introduce another
credential route. The core's
[positive provider-selection contract](../../plugins/agent-index/docs/external-provider-selection.md)
prevents missing or colliding manifests from falling back to a built-in source.
Unrelated malformed manifests retain their warning/skip behavior.

Before `serve`, `start` or `deploy` can admit an instance, initialize a store,
bind a listener or start workers, the host requires
`external-provider-source-v1` on the actual loaded indexing/default-worker
callables and the isolated core selected for worker execution. The existing
bounded installed-core probe uses the same prepared-only UV interpreter
admission as the worker owner and retains import-identity checks. It does not
execute a provider or provision a runtime. Missing, invalid or rolled-back
support refuses with the named contract gap; there is no equivalent legacy
fallback or full-history retry.
Settled lookup timeouts/output-limit failures return the normal pre-effect CLI
error. Unconfirmed native cleanup retains its exact process/Job owner and retries
through that owner's bounded cleanup API before any subsequent runtime admission;
pending cleanup is never converted into a settled refusal or a replacement lookup.
The cleanup check, lookup, isolated probe and owner publication/settlement share
one reentrant admission guard. Operational entry points acquire it before any
environment mutation and retain it through the complete environment/lifecycle
scope and restoration. Nested calls in that operation reuse the guard; an
overlapping embedded call refuses before changing the environment, starting
another lookup or overwriting an unsettled owner.

Git/GitHub forms, defaults and source/account identities retain their existing
baseline without requiring this optional capability. `config` still reports
syntax validity only: it imports no core, scans no manifests and proves neither
runtime compatibility nor provider availability. Lifecycle ownership, deployment,
credentials and existing-data migration remain separate responsibilities.

### Renewable Gateway ingestion credentials

Install the selected `[fleet]` extra and set a source's
`auth: {account: selected-account, gateway: /absolute/worker-policy.json}`.
This absolute, non-secret reference is retained in detached workers' explicit
source configuration. It selects the
[credential worker policy](../../fleet-manager/docs/gateway-runtime.md#worker-local-source-consumption)
and never resolves an ambient `gh` account or environment token.

For Git, also supply `remote: https://example.test/owner/repo.git` and a dedicated
absolute `path` for the independently materialized **bare** repository. An
existing non-bare or differently configured repository is rejected, not reused
or overwritten. `ref` must select a remote-tracking revision such as
`origin/dev` (the default is remote `HEAD`), not a stale local branch or tag.
Discovery fetches before recording a cursor and reads the verified commit;
initialization alone is not successful ingestion.

Each HTTP request/retry and Git fetch obtains a newly verified, acknowledged
source credential through the configured subscribed controller. Git uses
URL-scoped child-process configuration, not token-bearing argv or persistent
Git config; helpers, prompts, redirects and ambient Git tracing are disabled.
Credential acquisition, unavailable controllers, failed fetches and stale
Gateway sessions fail explicitly. There is no anonymous, old-checkout or other
account fallback. Sources without `auth.gateway` retain native behavior.

The issuer and credential custodian own access-token reference renewal,
private-key custody, enrollment and actual source permission verification.
This consumer does not issue tokens, provision a controller service, authorize
deployment or prove the operator's corpus/model parity.

## Pinned release bundles

Release inspection does not require host configuration or load the core.
A bundle contains the normal wheels for `agent-index-service`, `agent-index`,
`agent-zdd`, `agent-procutil` and `agent-dropin-registry`. Native third-party
dependencies remain governed package-manager dependencies, not bundled models
or an implicit client installation.

```console
agent-index-service release describe --bundle /absolute/release --source-commit <commit>
agent-index-service release verify --descriptor /absolute/release/release.json --expected-source-commit <commit>
```

`describe` prints a schema-1 descriptor containing the selected source commit,
service/core versions, host configuration schema and wheel identities/digests.
Save that output beside its wheels. `verify` requires an independently selected
commit pin and checks the descriptor, referenced files, wheel metadata and core
dependency constraints without importing or extracting wheel code. Invalid,
incomplete or modified bundles fail explicitly; verification never installs,
activates, rewrites configuration or changes a running host.

Wheel validation includes the mandatory `RECORD` inventory and member
hashes/sizes, not just the outer archive digest. Supported core metadata extends
through 2.6. Resource admission is explicit: metadata/RECORD at most 1 MiB,
10,000 ZIP entries, 64 MiB per uncompressed member, 256 MiB total decompression
and 512 MiB archive size. Legacy wheel signature files are permitted by the
format but are not authenticated by this verifier.

This is an **integrity and pinning contract, not a signature or release approval**.
The trusted release controller must select a real released `main` snapshot and
obtain its bundle/descriptor through its own authenticated source. Supplying a
commit string to `describe` does not prove that arbitrary wheel contents were
built from that commit. Neither command polls `dev` or silently trusts a
descriptor's own commit as the desired release.

The descriptor checks the five bundled distributions' declared version/extra
relationships, including both base and native core requirements. It is not a
complete third-party lockfile or a platform compatibility admission check.
Verified inputs must remain immutable until a future installer consumes them.

Selecting the legacy home/data/routing paths explicitly allows legacy native
colocation. **Do not run `serve` over an existing active instance:** use the
authorized lifecycle owner and `deploy` instead. No migration, installation,
engine startup, model spinup/spindown, autostart registration or configuration
rewrite is performed here. Service and worker runtimes must have the native
extras provisioned. Missing native dependencies fail before hosting.

## Compatibility and honest boundaries

The running marker, routing entry and HTTP health/status versions use this
distribution's version via `AGENT_INDEX_RUNTIME_VERSION`, not the plugin/core
version. `status` also reports `invoked_version` separately from the observed
service version and exits nonzero if not running. The legacy `plugin:
agent-index`, client paths, HTTP payloads, configuration module, rendezvous and
zdd protocols remain unchanged for existing clients.

Native persistence means existing LanceDB files plus local SQLite job state;
the API and workers still open them through the core. **Database separation is
not complete.** Warm query embedding uses the existing external `EngineClient`;
this distribution never provisions or cold-restarts an engine. Engine readiness
and task progress are not implied by `/health` process/read-admission health.
Only the existing local API listener is exposed; no new component/control/DB
ports or authenticated remote adapters are provided.

Remaining extraction seams are controller-to-persistence enqueue/claim/query,
execution-to-persistence checkpoint/batch reconciliation, controller-to-worker
assignment/progress/cancellation and query embedding/storage composition.
Future authenticated remote adapters need identity/role/job/source authorization
tests; a shared SQLite mount is not such an adapter.

Health-gated slot activation, authenticated release acquisition/build provenance,
durable supervision and rollback/schema policy belong to
the coordinator's next lifecycle/release slice. `deploy` is not an installer
or continuous restart authority. Never infer rollback safety from executable
version slots alone.

## Focused tests

Required PR CI path-gates the Linux/Windows controller contract smoke to service,
core, shared-library, runner/release-tool or CI changes. Real hosted/deployment
cycles stay in the exhaustive promotion and manual lanes:

```console
python tools/run-standalone-tests.py services/index --prepare --smoke
python tools/run-standalone-tests.py services/index --prepare
```

Released installs require `agent-index>=0.10.12.dev1`; earlier released cores
lack the explicit-source seam. The test runner alone overrides the core's frozen
`dev` source version while installing that same checkout's core. This does not
relax wheel metadata or the runtime compatibility check for ordinary installs.
Staging also requires `agent-procutil>=0.1.0.dev8` for strict assignment and
non-breakaway ownership. Local test preparation selects the same-checkout helper
explicitly despite its frozen `dev` version; real wheel bundles must satisfy
the released dependency floor.
Smoke preparation installs only the base core and test extra; native storage
and hosting extras are reserved for full/manual/promotion execution.
The native provider fixture covers the actual host-config/isolated-core/default
worker path with a real manifest/provider and temporary stores. Its isolated
runtime copies with withheld or future declarations refuse before state
creation, then accept the restored contract without package-version equality.
These fixtures qualify source composition, not an installed operator service.
Fresh-runtime controls also cover provider preflight with stdout, stderr or both
redirected to caller-owned `StringIO` streams, without replacing those streams.

The wheel carries the unchanged canonical stdlib versioned-runtime primitive as
a build-generated package resource. A source build requires the full released
checkout, or the complete sdist containing that resource. Sdist-to-wheel builds
work outside the repository; missing or conflicting copies fail explicitly.
No extra maintained source mirror or plugin dependency is introduced.
Editable/source-only imports remain suitable for read-only development, but
are not an installer runtime: staging requires a built, installed wheel.

The optional real staging integration test consumes an explicitly prepared
`STANDALONE_STAGING_TEST_FIXTURE` JSON containing descriptor, source commit,
Python/uv paths, hash-lock and uv-config paths. Its wheels must come from the
approved package source for that host. Run it with the installed package's
isolated interpreter; a source-only import intentionally lacks the built resource.

In an already provisioned test environment:

```console
python -m pytest services/index/tests plugins/agent-index/tests/test_standalone_explicit_sources.py -q
```

POSIX hosted/deployment tests require the contained runner above; their children
remain in its owner-controlled process group, including after abrupt pytest
exit. Windows additionally uses nested kill-on-close Jobs for per-test teardown.

The tests select temporary homes/config/data/routing and an isolated loopback
embedding-protocol fixture; they never read the real native service home or
use the production engine. They cover light imports, strict configuration,
native failure reporting, source isolation, existing-client interoperability,
real hosted startup and no model lifecycle requests. With the core installed in
the test interpreter, the real deployment test performs two zdd deployments,
checks serving after each updater exits, verifies custom data/routing/engine
configuration despite contaminated ambient settings, retains a queued task and
adopts a live **synthetic** worker PID across cutover. An assertion-failure test
verifies owned-tree teardown; Windows tests use direct windowless worker identity
and kill-on-close Job containment rather than trusting venv supervisor PIDs.
The wheel test requires the declared `test` extra's setuptools/wheel dependencies.
Distribution tests use short, unique build roots inside the contained runner's
sandbox to leave room for nested wheel/sdist paths on Windows. Metadata and
missing/conflicting runtime-resource checks remain unchanged.
Actual source-ingestion/embedding workers, first-touch installation, updater-Job
breakaway and release-slot lifecycle remain separate validation requirements;
synthetic-worker adoption does not prove all of those contracts.
