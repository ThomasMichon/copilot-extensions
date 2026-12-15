# Agent Worktrees — Configuration Reference

Every configuration option for a repo adopted by agent-worktrees.

## Config sources (layered)

### Ordinary preferences and protected policy

Ordinary launch preferences compose **built-in defaults → selected repository
base → explicitly bound knowledge graft → machine-wide preferences → selected
repository+machine overrides**. `headless`, `auto_fast_forward`, the
`agendas` mapping and the atomic `copilot_profiles` list use this order. The profile-assignment parser remains a
separate admission boundary: committed repository templates cannot arm a pool,
and knowledge binding does not grant credential, installation, hosting, review,
merge, or resource-custody authority. The source-specific protected readers
described below are not replaced by an unrestricted preferences graft.

The five portable knowledge keys are `copilot_profiles`, `profile_assignment`,
`headless`, `auto_fast_forward`, and `agendas`. Machine paths, `knowledge_repo`, credential
selection, `repos` blocks, and executable/policy hooks do not become portable
knowledge preferences. A missing optional binding is different from a named
binding that cannot resolve: the latter fails configuration-context acquisition.

Ordinary `related.yaml` reads use base → explicitly bound knowledge →
machine-wide → exact repository+machine sources, including stateful/converged
repositories. Knowledge source selection is independent of personal-state
write-policy flags. A named unresolved binding is a refusal, never an absent
optional layer or silent base fallback.

The machine-wide source is `<validated-registry-root>/related.yaml`, a native
configuration directory, not HOME or a repository checkout. Exact overrides
retain the canonical/legacy related paths below `get config-dir`. Source-tier
observations distinguish the two machine scopes; narrative paths remain relative
to the actual supplying file directory. Explicit foreign repository targets
use their own existing project/anchor resolver and project configuration; an
unregistered reference never borrows the launch repository's binding.

Machine-identity readers explicitly retain `family="registry"` source selection.
Their existing registry membership, precedence, aliases, write-state policy,
hosting admission and policy-trust classification are not ordinary preferences
and are not changed by the related-source graft.

### Read-data projection for other consumers

`agent-worktrees state-root --configuration --json` returns the read-only
`agent-worktrees.configuration` version-1 report. It contains:

| Field | Type and meaning |
|---|---|
| `context.repository_id` | Exact `repo-<normalized-remote-digest>` from the registered repository identity owner, never a directory basename. |
| `context.execution_machine` | Owner-resolved logical execution-machine identity. |
| `context.installation_cell` | Validated selected cell root; legacy mode uses its registry root. |
| `context.binding` | `bound` or `unbound`; unresolved explicit bindings fail rather than invent a source. |
| `context.base_root` | Absolute selected source checkout. |
| `context.knowledge_root` | Absolute read source, present only for a distinct bound knowledge checkout. It is **not** a writable-worktree grant. |
| `repository_machine_root` | Absolute owner-selected project configuration root, preserving normalized-remote identity receipts and installation-cell separation. |

The native launcher reserves `AGENT_CONFIGURATION_CONTEXT` after repository
and profile environment merging and projects this same JSON data. The shared
[`configuration_context`](../../../libs/configuration-layers/src/configuration_context/__init__.py)
adapter reads a matching-root projection without starting Worktrees, or reads
the CLI through a caller's existing qualified peer-launch prefix. Explicit
query/target selectors must not reuse another repository's projection.
Malformed projections and explicit binding/cell failures are errors; absence
of an optional legacy owner retains standalone defaults without fabricated IDs.
Source roots and JSON-pointer provenance are data, not trust or execution authority.

The exact `state-root --configuration --json` read selects native identity data
without acquiring launch, codename or PR policy. Native configuration layers,
machine identity, repository identity and explicit knowledge-binding errors
retain their normal owners.

In legacy installation scope, this read can use the existing authenticated
status-monitor control service. Its guarded `status-monitor.lock` publication
adds `configuration_owner: {contract_version: 1, endpoint: "127.0.0.1:<port>"}`.
The client also requires the running peer's `configuration-owner-read/v1`
health capability, ready/published state, and matching process birth and runtime
generation. Dependency imports finish before the capability is advertised.
Each request reads the native sources again; no configuration report is cached.
The discovered project supplies only a request-local fallback for `repo_name`;
configured machine and global values retain their standalone precedence.
If native drop-in acquisition uses a retained contribution after an
indeterminate read, the resident returns `unavailable` instead of reporting
that retained value as current. The client then uses the standalone path.

The optional `configuration-owner-read` action uses control-frame version 1.
Its payload contains `contract_version: 1`, absolute `cwd` and `registry_root`,
and the caller's `platform`. The receiver verifies the root and platform,
resolves the project from that directory, and returns
`{contract_version: 1, status: "ok", report: <existing report>}` or
`{contract_version: 1, status: "unavailable"}`. It does not change the process's
active project. Admission and drain handling include this read. The client
uses the existing bounded JSON-line transport, a shared 1.25-second resident
budget and a 64-KiB frame bound, then rechecks discovery before returning data.

Older callers ignore the additive discovery and health fields. New callers do
not send the optional action without advertised support. Missing, stale,
incompatible or unavailable residents retain the standalone read and its
existing report/error semantics, including after provider rollback. Structured
installation contexts and explicit `AGENT_CONFIGURATION_CONTEXT` projections
also retain their existing path. Relative registered roots use the standalone
path rather than borrowing the daemon's working directory. The optimization never starts a service or
changes installation selection, configuration, policy or credentials.

agent-worktrees merges configuration from the layers below at load time.
**Highest precedence wins**, per key (deep merge):

The three machine-local global files (`config.yaml`, `projects.yaml`, and
`repos.yaml`) always share one validated registry root. With no explicit
installation context that root is `~/.agent-worktrees`. An explicit context
selects the validated agent-worktrees cell plugin root; invalid or foreign
context fails without reading the legacy files. Per-project
Per-project config also follows the selected installation boundary:
legacy/default mode keeps `~/.{project}/config.yaml`; namespaced mode validates
the repository's normalized-remote identity receipt and uses
`<cell>/repos/<repository-id>/agent-worktrees/config.yaml`. The host-owned
Copilot session database remains outside this path.

| Precedence | Source | Path | Scope | Committed? |
|------------|--------|------|-------|-----------|
| **Highest** | **Machine-local** | legacy `~/.{project}/config.yaml`; namespaced `<cell>/repos/<repository-id>/agent-worktrees/config.yaml` | Per-machine overrides + machine paths (anchor, custom worktree_root). The **adapter** that makes a *foreign* repo compatible. | No |
| **Repository graft** | **Knowledge overlay** | explicitly bound knowledge repo's config | Portable preference keys only (`copilot_profiles`, `profile_assignment`, `headless`, `auto_fast_forward`, `agendas`); a standalone or converged repo may bind too. Machine-specifics and the binding never graft. Profile assignment retains its separate admission parser. | Yes |
| **Middle** | **In-repo** | `<anchor>/.copilot-extensions/agent-worktrees/config.yaml` | The repo's **own** committed settings — the base, shared by every machine. Legacy `<anchor>/.agent-worktrees/config.yaml` and `<anchor>/.agent-worktrees.yaml` remain readable. | Yes |
| **Machine tier** | **Global** | `~/.agent-worktrees/config.yaml` | Machine-wide preferences, above portable repository/knowledge preferences; protected machine identity and paths retain their native readers. | No |

**A repo designed for this system needs no machine-local file.** Its anchor
resolves from the repos registry (`~/.agent-worktrees/repos.yaml`), its settings
come from the in-repo config, and machine-wide defaults come from the global
config. Machine-local config is only needed to **override** a setting on a
specific machine, or to adopt a *foreign* repo (work product, external GitHub)
that carries no in-repo config.

- **Portable top-level fields** (`srcroot`/`machine`/`platform`/
  `copilot_profiles`/`profile_assignment`/`headless`/`auto_fast_forward`/
  `agendas`) resolve **machine-local > global > knowledge overlay (portable prefs
  only) > selected repository > detected/default** for ordinary preferences.
- **Per-repo settings** merge **in-repo flat settings < machine-local
  `repos.<name>` block**. The global tier carries *only* machine-wide top-level
  settings — never per-repo settings.
- No file holds the "full stack": the complete merged config for a target repo
  is **computed on-demand** by the loader from these layers. `agent-worktrees
  get …` reads through that on-demand merge.
- Legacy malformed optional YAML retains its native tolerant read. Explicit
  binding/installation errors and protected-policy parser failures are not
  converted into an optional missing layer.

### File inventory and reload contract

The field tables in this reference cover global/project `config.yaml`,
canonical in-repo `config.yaml`, legacy `.agent-worktrees/config.yaml` and
`.agent-worktrees.yaml`, marketplace config overlays, and `config.d` pointers.
Additional human-authored registries retain their dedicated schemas:
[`repos.yaml`](../skills/agent-worktrees-repos/SKILL.md),
[`projects.yaml`](../src/agent_worktrees/projects_registry.py),
[`related.yaml`](../src/agent_worktrees/related.py),
[`machines.yaml`](../src/agent_worktrees/machine_identity.py), and
[`accounts.yaml`](../src/agent_worktrees/accounts.py). Registry records are
identity/adoption/credential-routing data, not unrestricted ordinary preferences.
Generated tracking JSON, claims, worktree receipts, handoff journals, native
session databases and credentials are state and never configuration grafts.

Nested mappings deep-merge; ordinary lists/scalars/null replace atomically.
Each native parser determines whether a resulting null means default, absence
or invalid input. Unknown legacy optional fields retain native compatibility;
strict policy/identity schemas retain strict validation. Namespaced roots never
fall back across cells. Explicit `--project` and configuration-path selection
retain their precedence; no new basename/hostname selector is introduced.

Reads occur at command/launch acquisition. `cached_load_config_scope()` only
memoizes inside its explicit owner scope; a later command reacquires sources.
Changing files does not restart a daemon, reinstall a payload or change an
existing session's reserved projection. Acquisition reports retain uncertainty
and source-specific evidence; ordinary provenance does not certify protected
source completeness.

> **Version note:** the in-repo canonical path
> (`<anchor>/.copilot-extensions/agent-worktrees/config.yaml`) and the global tier are read by
> **agent-worktrees ≥ v1.5.3-dev34**. Older plugins read only the machine-local
> file plus legacy `<anchor>/.agent-worktrees/config.yaml` and
> `<anchor>/.agent-worktrees.yaml` compatibility paths — still honored as
> back-compat fallbacks when the canonical file is absent.

---

### Minimal public-safe examples

Repository preferences in `.copilot-extensions/agent-worktrees/config.yaml`
(native flat YAML mapping; no new schema wrapper):

```yaml
pr:
  enabled: true
  provider: github
  strategy: keep-alive
  source_attribution: codename
```

Local terminal environment in `<agent-worktrees get config-dir>/config.yaml`.
Replace `example-project` with the already-registered project alias; the owner
resolves its remote identity and cell. This is not a binding or an install:

```yaml
repos:
  example-project:
    session_env:
      TERM: xterm-256color
```

These blocks are inert examples, not publication/merge permission or a request
to change an operator's active configuration. `session_env` remains machine
owned; secret values and credential expressions do not belong in shared examples.

## Acquisition reports (Python owners)

`config.load_config_report(path=None, *, include_control_plane_related_pr=True,
include_knowledge_preferences=True, project=None)` returns an
`AcquisitionReport[Config]`. It calls the same `load_config` operation, with
unchanged arguments, precedence, optional fallbacks and caller-owned cache.
It does not replay acquisition to reconstruct missing evidence.

`inrepo_config_source.load_config_base_report(anchor, candidates, *, strict=False)`
returns an `AcquisitionReport[dict]` for the committed-ref/disk base only. It
excludes marketplace overlays and the rest of the full config load. Committed
reads remain offline, keep the same candidate order and one-hop branch policy,
and use the same bounded batch/presence/ordered-read fallback. An empty committed
mapping still permits the existing disk fallback. Reporting adds no Git probes,
parses, source rescans or hashes.
Every committed-policy Git read selects the explicit anchor through the existing
repository-isolation helper. Inherited repository/configuration selectors cannot
redirect those reads to another checkout's policy.

Reports separate the operational `value` from ordered, metadata-only
`observations` and sanitized `findings`:

- `absent` means every observed applicable source is authoritatively absent or
  unconfigured. A successfully parsed empty document is not a read failure.
- `complete` means the observed acquisition path completed without unresolved
  uncertainty; it does not mean the configuration grants authority or that the
  complete full-loader input frontier is known.
- `indeterminate` retains unreadable/malformed-source findings, unresolved
  higher-priority candidate failures and opaque child-owner boundaries, even
  when a lower layer supplies a usable value. Recovered batch/presence failures
  remain visible rather than becoming an invented successful acquisition.

`repos_registry_reader.read_registry_report(path, *, strict=False)` borrows the
original registry byte read, decoding, parser, schema and normalization path.
An originally missing native read is absent; a valid empty mapping is complete
only with original migration coverage. Invalid sources and skipped or discarded
fields retain uncertainty without removing healthy permissive contributions.
Writer-concurrency `_baseline` revisions and `invalid` markers are unchanged;
they do not establish completeness, retained-value authority or stable reuse.
Strict pre-read/ancestor selection remains unproven where no read outcome exists.
Strict errors keep their original identity or wrapping and causes.

Lazy migration observations describe only its original success, unavailable or
caught-error branch. Fallback still returns the exact input object, and successful
migration returns its original result; neither reporting nor consumers retry it.
Anchor/default helpers borrow the original registry observations and retain
originally suppressed failures. Projects acquisition observes its original presence,
UTF-8 read, strict parser, lazy migration and shape outcomes. A negative native
`exists()` remains indeterminate: it does not expose a raw stat result and is not
authoritative absence. Disappearance after positive presence and other caught
read/parser/shape errors remain indeterminate before installer suppression.
Parsed empty documents are complete without migration; mapping results require
original successful migration coverage. Failed/unavailable migration retains
its original input value and uncertainty, without retry.

Adoption defaults preserve repository-first branch selection, projects fallback
coercions and caller `setdefault` precedence. Original projects parser/reader
and callback boundaries retain per-call coverage; replaced wrappers cannot turn
successful sibling or discarded child observations into complete coverage for
their replacement value. Reporting never normalizes those replacement values.
Knowledge-preference observations describe the original owner's decision, not
complete acquisition of its child sources. Unbound, non-stateless and
unregistered gates can complete that decision while returning no preferences.
An owner-`complete` observation does not upgrade uncertain child reads, opaque
registry/in-repo boundaries or negative native `exists()` results; those findings
remain independently visible and keep the aggregate report indeterminate.
Originally suppressed unexpected exceptions retain type-only uncertainty, without
error bodies. The selected preference, in-repo-reader and anchor-resolver
callbacks remain unqualified when replaced, including wrappers that call an
original owner or restore themselves before returning. Reporting adds no replay,
read, parse or probe, and preserves the existing portable-key allowlist, tier
precedence, values and cache behavior. These reports remain `reusable=False`;
owner completion is not reusable-data certification.

Installation-context observations describe the original Python decision in
`registry_paths.installation_context()`, not its delegated validator's complete
acquisition frontier. An unselected context completes that decision while returning
`None` without loading a helper. A selected helper remains opaque and
indeterminate even when the original decision completes and returns its value.
The in-repo config consumer qualifies the exact callback selected after base
acquisition; same-globals wrappers, calls to nested originals and self-restoring
replacements cannot borrow original owner completion for their replacement value.
The resolver method is still bound before payload-root and environment argument
evaluation. Original results retain their identity, and original exceptions still
propagate without fallback or rewrapping; diagnostics retain only the exception
type, not its body. Reporting adds no read, parse, probe, replay or result cache,
and an original completed decision does not make these reports reusable.

Control-plane PR observations describe the original Python decision in
`config._control_plane_related_pr_map()`, not complete acquisition of its
discovery, config-source selection, graft or reader inputs. The no-control-plane
and empty-anchor paths can complete that decision without certifying the child
inputs. Originally caught inner discovery errors retain the anchor fallback;
outer caught errors still return `{}`. Their observations retain only the
exception type, never its body. An uncertain inner outcome remains visible when
the fallback supplies usable PR blocks, and delegated `config-owner` coverage
stays indeterminate even when the original decision completes.

The `load_config` consumer qualifies the exact callback selected at the original
late call site. Same-globals wrappers, nested calls to originals and
self-restoring replacements cannot borrow original completion for their returned
value. The config-source callee remains bound before the nested
`load_project_config` argument executes. PR filtering and `entry.pr` object
identity, repeated `local_path()` calls, callback order and fallback values are
unchanged. Reporting adds no read, parse, probe, replay or cache. Disabling
control-plane PR loading skips this decision; a config-cache hit neither replays
it nor manufactures acquisition observations. All reports remain `reusable=False`;
owner completion does not certify a stable input frontier or reusable data.

Original `config_sources.config_source_anchors()` calls now contribute their
ordered selection outcomes to the existing request-local collector. Registry
and ordinary-configuration families preserve their original base selection,
machine/knowledge ordering, global-file probe and error propagation. The
separate diagnostic `config_source_anchors_report()` retains its existing
failure-visible probes and partial-value recovery; it is not replayed to
reconstruct the value-only reader's evidence.

Machine-registry and execution-machine consumers qualify the exact source
callback selected before argument evaluation. Replacements, including
self-restoring wrappers or calls to nested originals, cannot borrow original
completion for their returned values. Default Git-root discovery, machine-root
classification, configuration selection, installation-root and state-root
resolution remain opaque child inputs. A negative original `is_file()` result
remains indeterminate rather than authoritative absence. Caught and propagated
errors retain type-only diagnostics, unchanged fallback values and original
exception/cause behavior. Reporting adds no read, parse, probe or discovery
replay, and no new cache.

Unresolved child acquisition frontiers remain opaque, including shared
machine-document parsing. Non-default committed parser callbacks likewise lack parser coverage.
A valid `Config` or mapping does not certify those owners. Fatal loads propagate
their original exceptions, never a success-shaped report. These observations are
not stable input witnesses.

Disk candidate/marketplace presence selection preserves the existing single
`Path.exists()` call and its exact native return/throw behavior. A negative result
is `presence-provenance-unavailable` uncertainty: that API can suppress stat
errors, so it cannot certify ordinary disk absence. The separate YAML-source
report and existing `source_probes` consumers retain their own authoritative
absence classification.

`repos_configuration_sources.mapping_report(path)` reports the strict owner's
original byte-read and parser outcomes. Its caught read-time `FileNotFoundError`
is authoritative optional absence; successfully parsed empty YAML is complete.
Other read errors and strict parser failures still raise without a success-shaped
report. `inrepo_config_source.load_config_file(..., strict=True)` consumes those
same observations; a replacement without owner provenance remains opaque.
No additional presence probe, byte read or parse reconstructs provenance.

The collector is request-scoped and restored on success or exception. Nested
reports isolate their observations; a collector cannot be consumed by another
thread, including through an explicitly copied context. Returned observations
are immutable tuples, not retained request collectors. Drop-in observations keep
the existing owner's entry verdicts, attribution and last-known-good retention
without copying configuration bodies or unstructured owner error text.

Within the existing committed-resolution snapshot scope, the same snapshot
retains both its value and original acquisition metadata; later reads do not
reacquire them. This is not a freshness witness. The separate `Config` memoization
cache still owns values without acquisition provenance. A report that receives
such a cached value returns `cached-config-unattributed` uncertainty without
forcing another load.

All reports remain `reusable=False`. `full-load-config-closure`,
`inrepo-config-closure` (including marketplace selection), and
`stable-owner-input-frontier` remain unavailable. These Python report seams do
not qualify stable write-version/input witnesses, migrate hook/memo consumers,
prove performance or establish live guidance delivery.

---

## Execution-space identity

Launch selectors accept both `--machine example-host --environment WSL` and
`--machine example-host-wsl`. The suffix decomposes into physical host
`example-host` and environment `wsl`; it does not make the native Windows
execution space local to its guest. Conflicting requests such as
`example-host-wsl` with `Win` are rejected. Historical worktree IDs, checkout
names and allocation references retain their original spelling rather than
being renamed by a launch selector. Canonical records do not persist machine
or environment labels: [reporter naming](execution-identity.md#reporter-naming-and-tracking-data)
is derived live, legacy naming keys are ignored and ordinary saves remove them.

A machine registry entry opts into independent execution-space identity with
`execution_platform: windows`, `wsl` or `linux`. Its registry key is canonical;
`physical_host` is optional grouping metadata, not registry or ownership
authority. Register Windows and WSL separately, such as `workstation-windows`
and `workstation-wsl`, even when their OS hostname is identical.

Select the current key through the execution user's own machine-local or global
configuration:

```yaml
machine: workstation-windows
```

The selected key and configured platform must match the actual execution
platform. A record's stored platform must also agree: retaining a key for its
native environment does not authorize legacy records created in another one.
New worktrees, including unowned creations, fail before source fetch when that
selection is invalid. Invalid registry data cannot supply a hostname fallback.
Each execution user retains its own validated registry root, project
registrations and settings; no records or preferences are copied between spaces.

Qualified references retain `registered-space-key/project/worktree-id`.
Existing records remain readable and are never automatically rebound. After
opting in, ambiguous legacy records and foreign-space lifecycle mutations are
refused; review their provenance before any separate migration. Cross-space
owned creation is still unsupported before allocation. This feature does not
add reservation/receipt authority.

Canonical records derive naming live rather than storing a machine label.
The legacy [machine-record repair selector](machine-record-repair.md) returns a
read-only retirement notice, including with `--fix`; old `--from-machine` and
`--to-machine` values neither select execution authority nor rewrite metadata.
Historical relationships and repair receipts remain unchanged.

Claim and handoff transactions recheck each freshly loaded source, consumer,
and child record while holding its sidecar lock. Authority comes from the
receiving execution user's registered project configuration, never a caller's
transport alias or supplied machine label. An unavailable project registration
is an explicit authority failure, not permission to mutate an orphaned ledger.
Registry reads reuse that resolved configuration, including its machine-registry
overlay; they do not reload the caller's ambient project. Project scalar reads
retain this authority check without scanning worktree identity.

Launch-seed staging, handoff receipts, completion, and removal also authorize
the freshly loaded record within the write lock, before changing either the
record or its seed sidecar. Authority rejection is a known error, never an
ambiguous daemon outcome or a post-send retry. A persisted seed without its
authoritative worktree record is retained for explicit recovery rather than
automatically removed. Clients require authority-aware daemon verb versions;
older resident implementations are never sent these mutations.

Registries without explicit execution-space declarations retain their legacy
lifecycle behavior. Distinct registered keys nevertheless do not become local
merely through shared hostname metadata. Keys cannot contain whitespace, path
separators or reference delimiters and must be unique without regard to case.

## Default-on agendas

`agendas.default` is a portable preference (`off` by default) that composes
through every tier like `auto_fast_forward`: built-in default → repository base
→ bound knowledge graft → machine-wide → repository+machine, and is accepted in
`config.d` drop-ins. To enable it for every project bound to a knowledge
repository, commit it to that repository's
`.copilot-extensions/agent-worktrees/config.yaml`:

```yaml
# <knowledge-repo>/.copilot-extensions/agent-worktrees/config.yaml
agendas:
  default: expected
```

A machine (or a single repository on a machine) can still opt out with
`agendas: {default: "off"}`. Quote `"off"` when convenient; YAML reads a bare
`off` as boolean false, which is accepted as `off`. Any other value (including
`true`) is rejected with `agendas.default must be one of off, expected`.

With `expected`, each session start (including resume) adds an `Agenda:` block
to the bound-session guidance and publishes the effective value for that
worktree's post-tool hooks. The hooks re-check on the same call/minute cadence
as the disposition nudge (`AGENT_WORKTREES_NUDGE_CALLS` /
`AGENT_WORKTREES_NUDGE_MINUTES`, counted and checked on write/shell tool calls;
see the README's tool hook scope) without resolving configuration themselves, so
a changed setting reaches a running session at its next start, resume or
`agent-worktrees status` disposition write. The
reminder is emitted only while no agenda lane is detected, and
`AGENT_WORKTREES_AGENDA_NUDGE=off` silences it. These switches are read from
the Copilot session's own environment and forwarded to the resident hook
service, so a session-level opt-out applies even when the resident was started
by another session. See
[Worktree agendas](worktree-agendas.md#default-on-policy).

## Machine-local config — `~/.{project}/config.yaml`

Optional. Only what is specific to **this machine**, or overrides. The installer
writes a slim version (project marker + anchor); machine-wide fields live in the
global config.

```yaml
repo_name: my-project             # which repos.<name> is the active/default repo
headless: false                   # CLI-only project (bare binstub lists worktrees)
auto_fast_forward: true           # FF a stale, clean worktree on resume (override)
agendas:
  default: expected               # ask sessions to adopt an effort agenda (default: off)

repos:
  my-project:
    anchor: C:\Data\Src\my-project          # machine path (or omit → from repos.yaml)
    worktree_root: C:\Data\Src\.worktrees\my-project   # only if non-default
    # default_branch / remote / pr / ... may live in-repo instead (below)
    copilot_path:
      windows: C:\src\copilot-runtime\dist-bin\win32-arm64\copilot.exe
```

> **Keep the overlay minimal — don't restate registry-owned facts.**
> `load_config` falls back to the registries/global for `anchor` (repos.yaml),
> `default_branch` (repos.yaml), `base_repo` (projects.yaml), and
> `srcroot`/`machine`/`platform` (global config). So an overlay that repeats any
> of these is **redundant** — a second copy that must be kept in sync. Set a key
> here only to **override** the registry value on this machine. `agent-worktrees
> repos doctor` flags redundant/conflicting overlay keys and `--fix` strips the
> redundant ones (comments preserved). A base-repo enlistment overlay typically
> shrinks to just `repo_name` + the `env_script` it alone provides.
>
> **`default_branch` itself is likewise redundant in `repos.yaml` for a repo
> that declares its own** (its in-repo `.agent-worktrees/config.yaml`, e.g.
> a repo whose real contribution branch differs from its GitHub-advertised
> HEAD). `repos add`/`repos clone` auto-derive the registry value from that
> declaration when `--default-branch` isn't given, and `repos sync` treats
> the in-repo declaration as authoritative over a stale registry value,
> self-healing an anchor left checked out on the wrong branch (clean trees
> only) rather than skipping it forever.


It may *also* carry the machine-wide fields below (they then override the global
config), but the slim form above is preferred:

```yaml
srcroot: C:\Data\Src              # parent of your repos (or ~/src on Linux)
machine: my-machine               # machine key (auto-detected if omitted)
platform: windows                 # windows | wsl | linux (auto-detected)
copilot_profiles:                 # optional: selectable backend profiles
  - name: cloud
    label: "Cloud (GitHub)"
  - name: local
    label: "Local model"
    env:
      COPILOT_PROVIDER_BASE_URL: "http://localhost:8090/v1"
    copilot_args: ["--deny-tool", "shell"]

profile_assignment:               # optional; default-off
  name: balanced-default
  mode: balanced-random
  armed: true
  profiles: [cloud, local]
  assignment_label: cohort-a      # optional opaque label
  eligible_lanes: [new, handoff-cutover]

repos:
  my-project:
    anchor: C:\Data\Src\my-project
    # ... per-repo keys (below)
```

### Top-level keys

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `srcroot` | string | `""` | Source root — parent directory of your repos. |
| `machine` | string | auto-detected | Local execution identity; native configured values remain unchanged, while WSL resolves a guest identity with `-wsl`. |
| `platform` | string | auto-detected | `windows` \| `wsl` \| `linux`. Selects which platform-keyed command map applies. |
| `repo_name` | string | `""` | Which `repos.<name>` is the default repo. Optional when exactly one repo is defined. |
| `headless` | bool | `false` | CLI-only project: the bare binstub lists worktrees instead of launching an interactive Copilot session. |
| `auto_fast_forward` | bool | `true` | On resume, fast-forward a clean worktree that is strictly behind upstream. Only ever a FF — never touches dirty / ahead / diverged worktrees. |
| `agendas.default` | string | `off` | `off` or `expected`. `expected` makes session-start guidance carry an `Agenda:` block (lane present/absent/unknown plus the next adoption commands from the `driving-effort-agendas` skill) and enables a throttled post-tool reminder while no agenda lane is detected. Adoption and every agenda edit stay agent-controlled; nothing is adopted automatically. Unknown keys or values are rejected. See [Default-on agendas](#default-on-agendas). |
| `default_copilot_account` | string | `""` | This machine's default **Copilot CLI** login for a repo with no explicit `copilot_account` override (see `repos.<name>.copilot_account`). Machine-local policy, not a portable knowledge-repo preference. Resolves selected project's machine-local `config.yaml` > active `config.d` drop-ins > global `~/.agent-worktrees/config.yaml`. Empty means no machine-wide preference (ambient Copilot login). [Repositories Configuration](repositories-configuration.md) supports revisioned local override set/reset without logging in. |
| `copilot_identity_switch_enabled` | bool | `false` | Master switch for the Copilot CLI identity-enforcement feature (`copilot-identity ensure`, run automatically at the start of every session launch, and available manually). **Off by default** — when false, `ensure` is a pure no-op regardless of `default_copilot_account`/a repo's `copilot_account`: it never mints a `gh` token, shells out to `copilot login`, or reads `~/.copilot/config.json`. Deliberately config-file based (not an environment-variable opt-out) so the choice is durable and visible in `config.yaml`. Same tiering as `default_copilot_account`. |
| `copilot_profiles` | list | `[]` | Selectable Copilot backend profiles (Tab-cycle in the picker). |
| `profile_assignment` | map | absent/off | Optional balanced assignment policy over existing `copilot_profiles`. Only a user-owned global, knowledge-overlay, or machine-local/per-project block can set `armed: true`. |
| `repos` | map | `{}` | Per-repo configuration, keyed by repo name. |

### Self-targeted launch identities

Explicit `resolve --machine` targets use the same identity matching as local
operations: the current key, hostname, identity alias, or display name selects
a local launch when the requested environment is native. A same-host WSL or
other-environment target still uses its configured transport.

### Execution machine identity

Machine maps are optional for local detection and configuration loading.
Missing, empty and unrelated-only maps do not require enrollment of the
current OS or substrate. A matching map customizes the local physical name and
execution key through the shared local-execution context. Explicit machine
selection still rejects invalid declarations, ambiguous matches and platform
conflicts. Ordinary configuration loading retains the configured or detected
name when optional topology fails, so a topology error cannot veto a proven
retained local checkout. Acquisition reports retain the failed observation.
Existing config-source routing includes machine-local project maps for ordinary
projects and bound knowledge overlays where applicable; no repository copy is
required to retain those customizations.
Naming facts do not grant receiving-project, record or allocation authority.
The existing execution-space mutation fences and configured-identity read
provenance remain independent; this configuration adapter does not relax them.
Update and launch runtime-policy evaluation retain the same current context
for physical-name lookup, including missing guest customization and literal OS
suffixes. Non-local target selection remains strict, and a present runtime
manifest still refuses omitted or foreign deployment selectors.

For legacy registries without execution-space declarations,
`machine` resolves machine-local > global > OS hostname. Repository config
does not override that precedence. Windows and native Linux retain the winning
configured string, or the OS hostname when unconfigured: there is no
alias-to-key ownership migration. Direct native topology detection retains its
existing `alias`-or-key result. WSL maps through topology keys or derives a
guest execution name from the literal OS hostname or established local binding.
A platform-like suffix in the actual hostname is part of the physical name:
an OS hostname `example-wsl` without a customization yields `example-wsl-wsl`
on WSL. An explicitly configured execution key remains unchanged.
Qualification follows the actual execution environment, not an inherited
`platform` path-selection override.

Related-repo availability compares topology-equivalent keys, hostnames, and
identity aliases without rewriting `config.machine` or the declared routing
target. This applies to local/machine loci, container availability, and doctor
checks even when native config retains its raw hostname.

Host and guest entries may share a raw `hostname`; the guest's hostname lookup
is qualified. Key/hostname/alias conflicts fail closed. `display_name` is human
metadata and may be shared between entries; unique legacy display lookups remain
compatible without shadowing identity fields. Explicitly selecting a duplicated
display label fails with an instruction to use an identity field.
Missing guest entries produce a warning and retain the qualified key only if it
is not already owned by a native entry; a collision fails closed. Optional null
hostname/alias/display-name labels are treated as absent. Machine context may borrow host metadata
without treating the host as local. With no topology, context still emits the
execution identity. `ssh.environments[].alias` is an independently configured
transport name and is never rewritten or used as execution identity.
Detection/config loading does not migrate historical worktree or claim owners.
In legacy registries, an old native-host ownership label can resolve locally
only through its exact trusted WSL worktree record: project, worktree id,
platform and configured checkout namespace must match. Claim lookup, liveness
and handoff checks share this record-scoped exception. It does not make a
native machine target local or relax registered execution-space authority.
Machine-context warnings go to stderr; stdout remains one JSON hook response.

### Same-machine AHP sessions

Agent-worktrees no longer owns AHP configuration or the create/verify/dispose
protocol flow. Configure same-machine AHP in Worktree Manager's
`~/.worktree-manager/config.toml` `[ahp]` block; Worktree Manager owns the
loopback endpoint, account/token resolution, protocol negotiation, and the
provider-side lifecycle operations.

Agent-worktrees keeps only the provider-neutral `execution_leg` record plus the
generic `execution-leg get/reserve/set/release/clear` verbs and the
finalize/cleanup barriers that treat `active` or `unknown` external legs as
live. The legacy on-disk `session_backend:` record still loads through the
reader-side compatibility shim, but it is no longer part of the supported
configuration surface.

The bare/direct `agent-worktrees` launcher consults `execution-leg get` only to
resume an already-established AHP session for the worktree. If no active AHP
execution leg exists, it launches normally and warns that establishing a **new**
AHP session now requires the Worktree Manager Picker.

Provider-owned lifecycle operations reserve the leg under the same
record/finalize fence before contacting the host. Concurrent lifecycle
operations fail closed while the reservation is `unknown`; publication requires
the reservation token. A newly created session is disposed before a failed
publication is rolled back, so stale or dead bindings are never advertised.

### Config drop-ins — `~/.{project}/config.d/`

A **service** can register machine-local config without editing the shared
`config.yaml`. Valid entries are sorted by name and deep-merged as a **base
UNDER** the machine-local `config.yaml` — so an explicit `config.yaml` still
wins, and multiple services coexist. The merged result then layers over the
in-repo + global tiers as usual.

Two entry classes are supported:

- `*.yaml` / `*.yml` — direct, permanent **operator-owned** fragments.
- `*.json` — a managed plugin pointer with exactly:

  ```json
  {
    "schema_version": 1,
    "plugin": "example-plugin@example-marketplace",
    "plugin_root": "/current/verified/plugin/root",
    "target": "/current/verified/plugin/root/config/fragment.yaml"
  }
  ```

Managed pointers activate only while the plugin is enabled globally or for this
project, the stored root exactly matches its current identity-verified root, and
the target is a regular YAML file canonically contained by that root. Each file
is parsed and structurally validated independently. Confirmed invalidity or
absence withdraws the fragment; transient registry/entry/target I/O retains only
that entry's last-known contribution. Operational warnings are bounded;
`agent-worktrees doctor [--json]` is exhaustive and report-only.

Use it for service-owned settings that shouldn't live in the committed repo
config. Example — a credential helper registering its askpass path so
`sudo -A` works in the session, without leaking a vault-specific key into the
shared repo config:

```yaml
# ~/.test-chamber/config.d/vault.yaml
repos:
  test-chamber:
    session_env:
      SUDO_ASKPASS: /home/me/.local/bin/vault-askpass
```

This operator fragment deep-merges with the repo's own `session_env` (e.g.
`COPILOT_FEATURE_FLAGS`), so both keys reach the session. (Read by
agent-worktrees ≥ 1.5.3-dev113.)

### Per-repo keys — `repos.<name>`

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `anchor` | string | **required** | The main checkout worktrees branch from. |
| `worktree_root` | string | `<anchor>.worktrees` | Where worktrees are created (a sibling folder by default). |
| `default_branch` | string | `master` | Upstream branch worktrees rebase/merge onto. |
| `remote` | string | `origin` | Git remote name. |
| `profile_assignment` | map | absent/off | Machine-local per-project override for the top-level assignment policy. This user-owned location may arm it; the committed in-repo block with the same key may only template/narrow. |
| `launch` | map(platform→list) | `{}` | Config-driven launch command per platform. Overrides the repo convention and built-in default. |
| `launch_recovery` | map(platform→list) | `{}` | Launch command used in recovery mode (`-Recovery`). |
| `copilot_path` | map(platform→string) | `{}` | Project-scoped Copilot executable. Uses `windows` or `linux` (`wsl` maps to `linux`) and supports `{work_dir}`, `{anchor}`, `{machine}`, `{repo_name}`, and `{home}` placeholders. The normalized launcher uses it for interactive, resume, recovery, and agent-bridge project launches without changing global `PATH`. An explicit `launch`/`launch_recovery` template remains authoritative. |
| `setup_hook` | map(platform→**path**) | `{}` | Repo session setup hook (a script path, relative to `anchor`). Declaring it opts the repo into the **normalized launch**: agent-worktrees' launcher runs the hook (context by argument — `-Machine`/`-Recovery` — not ambient env), then execs Copilot. The hook does repo-specific setup (vault, MCP) and returns; it must NOT launch Copilot. Skipped in recovery. |
| `env_script` | map(platform→**path**) | `{}` | Repo **environment-priming** script (a script path, relative to `anchor`). Unlike `setup_hook` (a child process whose env is discarded), the launcher runs this **in its own shell and captures the resulting environment** so the Copilot exec inherits it (Windows: `call <script>` then snapshot `set`; POSIX: `source` with `set -a`). For **Windows enlistment-style repos** whose build tooling only works inside a dynamically-established env (e.g. an Office/SPO `OpenEnlistment.bat` setting OTOOLS/VC++/SDK vars + PATH): a plain `copilot` there can read code but not build. Also opts the repo into the normalized launch; runs **even in recovery** (the build env is always needed). Ignored when an explicit `launch` template is set. |
| `session_path` | map(platform→list) | `{}` | Directories the normalized launcher prepends to `PATH` before launch (templated: `{work_dir}`, `{anchor}`, `{machine}`, `{repo_name}`) — e.g. `["{work_dir}/tools/bin"]`. The generic mechanism for a repo to expose its tool binstubs without an ambient PATH export. |
| `session_env` | map(str→str) | `{}` | Environment variables the launch plan applies to the Copilot session (e.g. `COPILOT_FEATURE_FLAGS: extensions`, or `SUDO_ASKPASS: "{home}/.local/bin/vault-askpass"`). Values are **templated** (`{work_dir}`, `{anchor}`, `{machine}`, `{repo_name}`, `{home}`) so a per-machine path is portable. Merged below the backend profile. This is how a repo contributes session env **without** an ambient export — and it works with the normalized launcher, where the setup hook runs as a child process and so cannot set env for the Copilot exec. |
| `validate_paths` | list[str] | `[]` | Repo-relative paths the `validate` command checks for. |
| `validate_hook` | map(platform→list) | `{}` | Compatibility parsing only; no longer executed during push/finalize. Move custom source validation into the adopting repository's required CI. |
| `service_paths` | list[str] (globs) | `[]` | Globs for service discovery (`services` subcommands). |
| `bootstrap_services` | list[str] | `[]` | Opt-in additional service names (discovered via `service_paths`) that the normalized launcher must confirm are current **before** starting Copilot, alongside agent-worktrees itself. The launcher declares no facility- or repo-specific service names by default -- a repo names its own here rather than the launcher assuming one exists. |
| `post_install_hook` | map(platform→list) | `{}` | Command run after install, per platform. |
| `pr` | map | *(disabled)* | PR-workflow policy — see below. **Can also live in-repo.** |
| `base_repo` | bool | `false` | Drive the anchor directly with **no worktrees** (for repos that can't use worktrees, e.g. enlistment-based monorepos). Pair with `env_script` (Windows enlistment env) or a custom `launch`. |
| `stateless` | bool | `false` | This repo is a stateless harness routing personal state to a bound knowledge repo (see `Config.knowledge_repo`). Implies `requires_external_state_root`. |
| `requires_external_state_root` | bool | `false` | Personal state (efforts/visions/logs) must be written to a separately-bound knowledge repo; the resolver refuses rather than falling back to this repo. |
| `require_application_readiness` | bool | `false` | Require the selected Machines owner's read-only required-application observation before ordinary New authoring. Missing, unsupported or incomplete observation refuses before initial request admission/allocation; no implicit install, sign-in or restart confirmation. |
| `compose_knowledge_plugins` | bool | `true` | When false, never graft the paired knowledge repo's marketplaces/plugins into the harness session overlay. |
| `copilot_plugin_profile` | string/null | absent | Anchor-relative strict JSON tool plugin settings. Supports only `extraKnownMarketplaces` and boolean `enabledPlugins` (including false). Independent of personal composition and launch env/argument profiles. |
| `knowledge_only` | bool | `false` | This repo is a **knowledge-only companion**: it exists solely to be carved as another project's paired `-k` knowledge worktree, never driven directly. `create` (and the interactive new-worktree flow) refuses a standalone worktree for it; binstub reconcile skips/reclaims its `<repo>` binstub; the Worktree Manager excludes it from implicit-default/ambiguous-selection project listings. The internal pairing carve is unaffected. Set the matching registry `repos add/update --class knowledge` too so `repos list`/the Manager's repo view reflect it. See the `knowledge-only-repos` effort. |

### Required applications before New authoring

`require_application_readiness: true` opts this repository into required-module
observation after validating any configured knowledge binding. An absent binding
does not block basic local New; personal storage and coordination requirements
remain independent. The native New planner
and initial structured New admission enforce it; creation-time rechecking keeps
an admitted-but-unstarted request's original allocation recoverable. Source-only
allocation, existing sessions and recovery do not acquire this New-only gate.
Base-repo `--new` and `--auto` requests use the same source admission before a
launch plan; ordinary base-repo launch and recovery retain their exemptions.
Absence/false preserves the prior behavior; nonboolean values are invalid.

The observation uses the selected Machines runtime's existing
[`installation-repair --required`](../../agent-machines/README.md) contract, not
another health database or an executable found on PATH. It is caller-contained
and bounded to one 60-second selection/observation/cleanup budget, reserving five
seconds for settlement. A refused, interrupted, changed, unsupported or
not-ready result cannot pass. A fully observed empty required set can pass.
Machines payload lookup uses the explicitly addressed checkout's effective
marketplace declarations, not the ambient working directory. An authored local
directory source is read in place without requiring a copied installed payload.
A missing or invalid local source refuses rather than selecting a stale copy;
without a local declaration, the canonical copied-payload path is unchanged.
Explicit installation context still takes precedence through its same-cell
owner. The installed peer's completed interpreter and capability descriptor
remain required. This read-only lookup, also used for accepted knowledge
defaults, neither enables a Copilot plugin nor installs or starts its runtime.
The caller-owned observation qualifies readiness inputs only, not a repair
plan or every unrelated file in an enabled payload. Its digest cannot authorize
an installer apply. Required-owner qualification and inventory completeness
remain mandatory; an unavailable enabled contribution is not silently optional.
Failures distinguish profile selection, runtime selection, observation and
profile revalidation. A budget exhaustion names that stage rather than implying
that a qualified runtime lacks support; raw child arguments and output are not
included in that diagnostic.
When `copilot_plugin_profile` changes the intended roster, re-register the
project to stage it before retrying New. Admission compares that owner's
prospective settings with the staged anchor without writing them, checks again
after observation, and retains the checked profile input for later New staging.
An edited or unstaged profile cannot silently activate a different roster after
the application check.
New also observes the actual prepared worktree before returning its launch plan,
because its Git tree, local settings or paired preparation may enable different
plugins from the anchor. This check also runs when launch preparation is
deferred. It uses the original checked profile input and a separate 60-second
observation budget, not an unbounded extension of the pre-allocation read.
If it refuses after allocation, the error retains the created worktree identity;
repair and recover that existing worktree rather than repeating New. Existing
sessions, explicit recovery and source-only allocation keep their exemptions.
Open **Configuration > Application Readiness** to inspect and explicitly repair;
use **Installation & Updates** when its owner/runtime is unavailable, then retry.
Admission does not supply credentials, install applications or attest restarts.
This is installation readiness, not proof of every service or authentication
scope. Domain-specific requirements retain their owning contracts.

**Adoption and rollback:** the exact executing Worktrees distribution must ship
`agent_worktrees/new-admission-v1.json` with contract
`agent-worktrees.new-admission`, version `1`, and `required_applications: 1`
before an adopter enables this setting. An older Worktrees reader ignoring the
key does not enforce it; do not enable or retain a mandatory requirement through
such a downgrade. The selected Machines distribution must carry
`agent_machines/installation-repair-v1.json` with required-selection and
`caller_owned_readiness` capability version `1`, read-only support and project-root
identity. The enclosing read uses `--caller-owned-readiness` so POSIX probes
cannot detach from the finite owner's group; Windows retains Job containment.
Missing, invalid or unsupported
Machines metadata refuses only an opted-in New operation, without trying a weaker
selection or self-provisioning. Newer payload metadata is not runtime support.
Legacy completed slots and validated same-cell peers use their existing native
runtime selectors. Legacy invokes the exact completed interpreter directly;
same-cell peers retain their pinned build identity. An unqualified selection is
unavailable, not permission to fall back across installations. These additive
declarations preserve standalone syntax and introduce no deprecation; the new
enclosing-lifetime mode is emitted only after its provider capability is qualified.

### Project-native plugin settings

Declare `copilot_plugin_profile: .copilot-extensions/tool-plugins.json` in
repository policy, a per-project override, or an attributed `config.d` repo
fragment. The profile contains only native Copilot marketplace and plugin
settings, not a universal plugin roster or an operator's generic knowledge list.
It remains native per-repository selection metadata, parsed by `config_sources`,
not one of the four ordinary portable preferences passed to `configuration_layers`.
The existing repository-base/per-repository override merge selects it, including
an explicit null opt-out; the path remains anchor-relative rather than relative
to a machine preference document. Parsing itself acquires no knowledge binding
or write authority.
Profile files and local marketplace directories must stay inside the registered
anchor, without links, junctions, traversal or ambiguous root custody.

Register stages the anchor and existing common-Git worktree family. Normal
create/preparation stages each checkout, independently of personal binding.
Native `.github/copilot/settings.local.json` then works with plain settings
lookup without a running Manager at launch. Personal composition still requires
the existing binding and pair integrity checks.

The existing workspace lease and atomic settings writer serve both contributors.
Tool staging acquires the installation owner guard before the workspace lease,
revalidates the registered root and Git family inside that boundary, and retains
the guard through the actual write so unregister cannot interleave retirement.
One family census is reused only within that guarded operation; each written
target still revalidates its registered root and isolated Git common directory.
Any family member registered to another project is refused before staging or
retirement. Registry acquisition is strict; Git custody failures are projected
as tool-admission failures, not successful empty ownership.
Separate exact-value tool receipts identify project, anchor and profile; equal
unmanaged values are not adopted. Equality is JSON-type-sensitive at every
depth, so numeric edits cannot impersonate booleans. Local marketplace paths
are normalized once, validated and emitted from that same checked path.
Modified local choices survive, and conflicts with personal/operator values are
reported explicitly. Missing live values do not transfer ownership between tool and personal
receipts; conflicting generated ownership is removed before a personal write,
and tool ownership conflicts refuse that checkout's write unchanged.
Malformed JSON and JSONC
overlays and duplicate JSON object keys are refused, not reformatted. Selected
tool-roster conflicts fail registration, creation and launch preparation rather
than reporting full readiness for a partial selection. Base and resume resolvers
consume that explicit tool-admission failure even when instruction-copy work is
deferred; ordinary optional instruction-copy warnings remain fail-open.
Legacy-local equality cannot override a conflicting higher-precedence native
selection. Personal exclusion never
retires an unreceipted or another contributor's choice, even when it matches
legacy personal values. Existing markerless marketplace compatibility remains.
An empty compatibility-only guard is not a personal ownership receipt and does
not disable legacy anchor-to-pair migration. Git family paths retain their exact
NUL-delimited spelling, including quoted names and native trailing whitespace.
Setting the profile to null retires only
tool-owned unchanged values; `compose_knowledge_plugins: false` leaves tools
active. Mixed contributor documents carry a version-2 personal guard so an
older version-1 owner refuses them instead of retiring tool values; this does
not qualify actual native Copilot inference or every older consumer.

Normal unregister first performs its existing outstanding-work/claims bounce.
Only after closure does it retire project-owned tool receipts in the verified
anchor/worktree family, leaving personal and unrelated data. Explicit force
does not settle work. Family cleanup is incremental, not a family-wide atomic
transaction: failure retains registration and the root-scoped retry evidence,
and reports already-completed checkout effects for the normal retry.

An adopter's selected `machines.yaml` may declare a paired control plane:

```yaml
control_plane:
  project: example-harness
  harness: example-harness
  knowledge: example-knowledge
```

`agent-worktrees knowledge control-plane --path <machines.yaml> --json` is a
read-only, no-project front door. It returns a version-1 object containing the
source path, native execution `platform`, declared roles, `paired`, `legacy_project` and
`legacy_compatible`. It needs neither a pre-existing machine-local harness
config nor a running Bridge. It does not register, bind or launch anything.
Missing, malformed and conflicting declarations return an explicit error.
The platform comes from the shared execution-root classifier, not a caller's
`WSL_DISTRO_NAME`; containers on a WSL kernel remain Linux.
The POSIX installer follows the same precedence when recording platform:
Docker/OCI marker files or container cgroups identify Linux before Microsoft
kernel-release or `/proc/version` hints identify genuine WSL.
Legacy scalar/project-only declarations retain their executable project and
report no companion.

The optional `harness-knowledge` setup writer consumes this declaration to
establish the existing machine-local `knowledge_repo` pointer after native
canonical-registration and configuration-root validation. Keep the selected
pair in the adopter's configuration, never in a shared harness's committed
configuration. Existing knowledge-class registrations support the paired
worktree lifecycle without becoming standalone agent projects.

**Platform-keyed maps** (`launch`, `launch_recovery`, `validate_hook`,
`post_install_hook`) use the keys `windows`, `wsl`, `linux`, each mapping to a
command expressed as a list of arguments:

```yaml
launch:
  windows: ["pwsh.exe", "-NoProfile", "-File", "scripts/setup.ps1"]
  linux:   ["bash", "scripts/setup.sh"]
```

`setup_hook` is a **path** (not a command list); `session_path` is a list of
directories. Both are platform-keyed:

```yaml
setup_hook:
  windows: "tools/setup/session-setup.ps1"   # relative to anchor
  linux:   "tools/setup/session-setup.sh"
session_path:
  windows: ["{work_dir}\\tools\\bin"]
  linux:   ["{work_dir}/tools/bin"]
```

The normalized `setup_hook` surface is also the supported cooperative boundary
for write-capable setup. Before the hook runs, agent-worktrees resolves and
validates the per-project machine-local root (`~/.<project>/`) through
`agent-worktrees config-root`, then exports it as
`AGENT_WORKTREES_CONFIG_ROOT`. A hook that writes concrete operator or product
configuration must write beneath that root. An explicit destination can be
preflighted with `agent-worktrees config-root --destination <path>`; a path
inside a stateless checkout fails before the hook executes. Custom `launch`
commands and legacy `tools/setup/setup.*` scripts are outside this cooperative
boundary and must invoke the same resolver themselves before writing.

Select a local Copilot build for one project without replacing the ambient
`copilot` command:

```yaml
repos:
  my-project:
    copilot_path:
      windows: "C:\\src\\copilot-runtime\\dist-bin\\win32-arm64\\copilot.exe"
      linux: "{home}/src/copilot-runtime/dist-bin/linux-arm64/copilot"
```

The selected file must be directly executable. For a source build that is
started through another interpreter, point this setting at a small executable
wrapper or at the build's standalone executable.

`env_script` is likewise a **path** (relative to `anchor` unless absolute). It
suits a Windows base-repo enlistment whose build env is established by a setup
`.bat` — declare it and drop any hand-authored `call …bat && copilot` wrapper:

```yaml
repos:
  SPO.Core:
    base_repo: true
    env_script:
      windows: "otools\\bin\\OpenEnlistment.bat"
```

### Persisted model/effort/Fusion/context preference at launch

Fresh-conversation launches built by `_build_launch_cmd` append `--model`,
`--reasoning-effort`, `--fusion-tier`, and `--context`
flags derived from the persisted `~/.copilot/settings.json` keys `model`,
`effortLevel`, `fusionTier`, and `contextTier` — whichever are present and
non-empty. This exists because Copilot CLI has been observed to ignore its
own persisted settings values at startup, honoring only an explicit CLI flag
or a mid-session `/model` change; without this, a machine's intended default
model/effort/context tier is only a preference, never a guarantee (see the
facility's `agent-machines` plugin, which is typically the sole writer of
that settings file). The settings file may contain `//` line comments
(JSON-with-comments); the reader tolerates them rather than silently
dropping every preference on a strict-JSON parse failure.

The launcher passes the configured `fusionTier` as `--fusion-tier` only when the effective launch model is `auto` (matching Copilot CLI's requirement that Fusion tier applies only to `auto`). When the effective model is a named non-`auto` model or is unset, `fusionTier` is omitted so Copilot CLI does not reject the launch. It does not choose a tier or verify the CLI's orchestration behavior. Removing the setting disables its injection without changing the other preferences.

Resume, including recovery, embodiment and restart of an existing conversation,
does not inject ambient `model`, `effortLevel`, or `fusionTier` defaults. Instead,
the launcher reads the resumed session's last-known model, reasoning effort,
Fusion tier, and context tier (observed incrementally from the session's
`events.jsonl` while ignoring subagent model events, and persisted on the
worktree/session record on creation and session end) and re-expresses those
values as explicit CLI flags so Copilot CLI retains mid-session `/model`
switches across Resume. When no session selection is recorded, model, reasoning
effort, and Fusion tier are left to Copilot and context still falls back to
`contextTier`. Fusion tier is not reasoning effort.
The resume target is selected before preference injection. Embodiment refuses a
fresh/resume transition during preparation rather than launching a command with
the wrong preference policy.

An explicit `--model`, `--reasoning-effort`, `--fusion-tier`, or `--context` already present
*anywhere* in the assembled launch command — a configured `launch` template,
`copilot_args`, or a backend profile's `copilot_args` — always wins; this
never duplicates or overrides it, bare or `=`-form. No
`~/.copilot/settings.json`, or none of these keys set, means no flags are
injected; the launch falls back to Copilot's own default resolution.
Launch reads those defaults without restoring or rewriting global settings. On a managed machine, the file is the applied output of `agent-machines`, not a fresh desired-state resolution; unapplied configuration changes or local drift can therefore affect the launch.
Settings changes belong to explicit machine setup/restore or configured
background maintenance, not per-worktree or per-session startup. Folder pretrust
is independent and remains enabled.

**Not applied to ACP sessions** (`--acp`): Copilot CLI ignores these CLI
flags in ACP mode. `agent-bridge`'s ACP client carries model/effort through
its own configuration path there instead; context tier is not yet carried
through ACP — a separate, tracked gap outside this mechanism's scope.

### Backend profiles — `copilot_profiles[]`

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `name` | string | **required** | Profile id (must be unique; duplicates are dropped). |
| `label` | string | = `name` | Human-readable label shown in the picker. |
| `env` | map(str→str) | `{}` | Environment variables exported for the session. Keys must be valid env-var identifiers. |
| `copilot_args` | list[str] | `[]` | Extra arguments passed to `copilot`. |

**Scope (known gap, tracked):** `profiles[0]` is used as a default only inside
the **interactive Tab-cycle picker** flow (a bare binstub invocation with a
TTY and no explicit worktree). `resolve --base`, `resolve --json
--worktree-id <id>` (the path `embody`, `agent-bridge`, `agent-dispatch`, and
any background/headless launcher goes through), and a plain resume/new call
all resolve `profile=None` unless the caller passes an explicit `--profile
<name>`. A declared `copilot_profiles` entry does **not** yet act as a
universal default the way the persisted-settings mechanism above does — see
[ThomasMichon/copilot-extensions#4849](https://github.com/ThomasMichon/copilot-extensions/issues/4849).
Until that lands, prefer the persisted `~/.copilot/settings.json`
`model`/`effortLevel`/`fusionTier`/`contextTier` mechanism above for a default that must
survive every launch path; reach for a named `copilot_profiles` entry plus an
explicit `--profile` when a specific call site needs it (e.g. a different
backend/provider per profile, not just a model string).

### Balanced profile assignment — `profile_assignment`

Profile assignment is an explicit, default-off policy over the existing named
profiles above. It never defines model/backend semantics itself: the selected
`CopilotProfile` contributes its normal `env` and `copilot_args` to the ordinary
launch planner.

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `name` | string | **required when configured** | Stable policy identifier. |
| `mode` | string | **required when configured** | Currently `balanced-random`: a deterministic shuffled bag emits each pool member once per generation before reshuffling. |
| `armed` | bool | `false` | Enables assignment. Only user-owned global, knowledge-overlay, or machine-local/per-project config has arming authority. |
| `profiles` | list[str] | `[]` | Non-empty user-owned pool of names already present in `copilot_profiles`. |
| `assignment_label` | string | `""` | Optional opaque label persisted with each assignment; agent-worktrees assigns no analytics meaning to it. |
| `eligible_lanes` | list[str] | `[new, handoff-cutover]` | Eligible new-session lanes. Supported values are `new` and `handoff-cutover`. |

`armed` is strictly boolean. Quoted values such as `armed: "true"` are
configuration errors rather than truthy aliases or silent disarming.

Eligibility is deliberately narrow:

- `new` covers a cold/new generation in a tracked, user-origin, interactive CLI
  worktree. A launch retry reuses the same pending token and bag position.
- `handoff-cutover` treats the successor as a new generation. Retrying the same
  pending cutover reuses its assignment.
- Ordinary resume replays the assignment bound to that Copilot session, even if
  the policy was later disarmed. It never advances the bag. If that persisted
  profile is absent or renamed on the current machine, resume warns and falls
  back to the ordinary default/manual profile rather than failing.
- An explicit `--profile` remains authoritative and stays outside assignment.
- Recovery launches, base-repo launches, ACP/bridge sessions, daemon/system
  worktrees, and agent-delegated worktrees are hard-excluded; configuration
  cannot opt them in. Exclusion does not clear the ordinary concrete profile:
  the picker/launch path retains its selected default or manual profile,
  including that profile's arguments and environment.

Launch-class exclusion happens only after authoritative user configuration is
validated. An invalid armed user-owned policy therefore fails before any
worktree mutation even when the caller supplied `--profile`, requested
recovery, or selected another excluded launch class. A malformed repository-only
default-off template remains non-load-bearing.

The project-local state file stores the installation seed, bag
generation/position, token-keyed pending outcomes, and terminal history.
Compaction never evicts a live pending assignment, so the ledger may
temporarily exceed its history limit until assignments bind or expire. The
pending record is durable before the launch plan is returned. Session
registration binds its token to the actual Copilot session id and retires the
one-shot capability. Public worktree/session records never contain the token.
An unbound token expires to `abandoned` on a launch, session-registration, or
status/list maintenance pass and retains its consumed bag position. Corrupt,
future-schema, unreadable, or contended optional state emits a bounded warning
and the core launch/session lifecycle continues without assignment; invalid
armed user configuration still fails before any worktree mutation.

---

## PR workflow — `repos.<name>.pr` (machine-local **or** in-repo)

Optional `publication_origin: {id: control-plane, labels: [source:control-plane]}`
defines an inert policy selected only by explicit publication options.
See [publication-origin labels](pr-publication-labels.md) for attachment,
worker export, additive reconciliation and metadata-only repair.

Optional `publication_checks` configures fixed built-in self-review and scope
checks that gate managed code publication. No external check commands or dynamic
registry are accepted. See [publication checks](pr-publication-checks.md) for the
strict schema, related-repository configuration and central `pr-watch checks`
commands. Omission preserves existing defaults.

Controls whether sign-off goes through a pull request instead of direct-push
finalization. This block can be set in the machine-local config **or** in the
in-repo overlay (below); the native config loader overlays machine preferences.
Protected repository policy remains independently authoritative at operation
admission and is not waived by this ordinary merge.

| Key | Type | Default | Meaning |
|-----|------|---------|---------|
| `enabled` | bool | `false` | Turn on PR mode — makes `create-pr` available. With `enabled` alone the PR path is *optional* per worktree: it is taken once a `create-pr` has run; a worktree with no PR record still finalizes direct to the default branch. |
| `required` | bool | `false` | **Enforce** PRs: `push-changes` and the unmerged-work guard in `finalize` refuse the direct-to-default-branch path. The only way to land work is `create-pr` → open PR → merge. **Implies `enabled`.** |
| `provider` | string | `gitea` | `gitea` \| `github` \| `azure-devops`. Selects which sub-agent / CLI opens the PR. |
| `strategy` | string | `keep-alive` | Default disposition after `create-pr`: `keep-alive` (keep the worktree open to iterate on review feedback, pushing updates to the feature branch) or `detach` (finalize the worktree immediately; resume later via a fresh `create`). **`keep-alive` is the safe default** — driving every opened PR through to merge is the default conduct, so an unset `strategy` fails safe here, never to `detach`. Does **not** affect squash timing — squashing (when it happens at all) is always driven by `create-pr`'s own publish-vs-reuse decision (see `head_scheme` below and `pr-workflow.md`'s "Head scheme + branch topology" section), never by `strategy`. |
| `branch_prefix` | string | `feature` | Prefix for generated feature-branch names (e.g. `feature/<slug>-<suffix>`). Used by the `snapshot` head scheme and as the `{prefix}` token in `head_pattern`. |
| `push_timeout_seconds` | number | `180` | Positive, finite per-attempt deadline in seconds for managed PR-head pushes (`create-pr`, including reruns, and PR-mode `push-changes`). Set a larger bounded value when valid pre-push hooks need longer. Booleans, strings, null, zero, negatives, non-finite numbers, and values whose dependent budgets exceed portable signed 32-bit millisecond wait limits are configuration errors. Real hooks still run; expiration terminates the entire push/hook process tree. A complete authority holder allows four push attempts, eight bounded network acquisitions (base/fork acquisition, reconciliation, independent head proofs, final readback and remote discovery), and 90 seconds of local work: `holder = 4 * timeout + 8 * network_hard_timeout + 90`. Publication-lock waits cover that holder; PR-update wait/stale budgets cover authority contention plus the caller's complete publication (`2 * holder`). Network reads use a five-minute absolute ceiling and a resettable thirty-second output-idle warning; credential preparation and authentication retries share their original acquisition deadline. Legacy remote discovery shares one five-minute acquisition deadline across all configured candidates, rather than granting each candidate a fresh budget. |
| `head_scheme` | string | `refspec` | How `create-pr` publishes the PR head — **naming + push mechanism only**. Both schemes leave the local worktree on `worktree/<id>` at its current PR-head commit (the squashed commit on first publish; a later reuse push against an already-open PR adds its new commits on top unsquashed, see `pr-workflow.md`'s "Head scheme + branch topology" — either way `worktree/<id>` is never reset off it, #1804). `refspec` (default, #1815/#1899): push `worktree/<id>` directly to the provider-resolved PR head ref — for example `worktree/<id>:refs/heads/pr/<slug>-<suffix>` on non-Azure-DevOps repos, or `worktree/<id>:refs/heads/user/<username>/<slug>-<suffix>` on Azure DevOps when no explicit `head_pattern` overrides it — with no local feature branch. Requires the repo's pre-push hook to permit the mediated push (honor `AGENT_WORKTREES_PR_PUSH=1`). `snapshot` (legacy/compatible): copy the current PR-head commit onto a separate local publish branch (`feature/<slug>-<suffix>` by default; Azure DevOps still defaults to `user/<username>/<slug>-<suffix>` when no explicit `head_pattern` is set) and push that — no reset, no checkout dance; needs no pre-push-hook cooperation, so it's the safe opt-out for a repo whose hook still blocks the refspec push. A parallel `--new` PR auto-falls-back to a snapshot ref even under `refspec`. A present-but-invalid value falls back to `snapshot` (the compatible scheme), not the refspec default. |
| `head_pattern` | string | *(provider/scheme default)* | Template for the PR head branch name. Tokens: `{prefix}` `{slug}` `{suffix}` `{username}` `{machine}` `{topic}`. Empty ⇒ provider-aware default: `azure-devops` uses `user/{username}/{slug}-{suffix}` regardless of `head_scheme`; other providers keep the scheme defaults (`pr/{slug}-{suffix}` under `refspec` and `{prefix}/{slug}-{suffix}` under `snapshot` / `feature/<slug>`). `{username}` resolves from the repo's git identity (`user.email` local-part, then `user.name`). `create-pr --topic <token>` slugifies the token and folds it into those generated defaults as `...-{topic}-{suffix}`; an explicit `head_pattern` uses it only when the pattern itself references `{topic}` (otherwise `--topic` is a no-op with an informational note). **When `source_attribution` isn't `true`, a `head_pattern` (or an explicit `--branch`, or an existing-PR-reuse) whose effective resolved head embeds `{machine}`, the raw worktree id, or an unresolved `{worktree_id}` marker is a hard `create-pr` error, not a warning** — see `attribution-audit` below.
| `source_attribution` | bool, or `"codename"` | `"codename"` | Embed a hidden marker in the initial PR body and publish later pushed heads as dedicated managed PR comments. Consumers use the newest marker. `"codename"` (default, codename-attribution-by-default) — a public-safe marker carrying the worktree's assigned codename (see `agent_worktrees.codename`), for a public repo that still wants an author to trace a stalled PR back to its worktree without publishing anything that decodes on its own; resolve it via `resolve --codename`/`embody --codename`, which resolves locally first and then via an automated cross-machine SSH scan (Phase 3) — a match on a different machine reports it (fails closed) rather than launching remotely. When the worktree is itself claimed as an outbound resource by another worktree (`owner_ref`), the marker also carries an optional `root=<codename>` field naming the ROOT ancestor worktree's own codename (`agent_worktrees.root_chain`; full detail: `docs/architecture.md`'s *PR Attribution & Codenames* section) — never a raw identifier, and omitted whenever that chain can't be safely resolved. Under `"codename"` mode specifically, the marker may also carry a THIRD, independent `enc=<token>` field — an AES-256-GCM-encrypted full identity (`agent_worktrees.identity_marker`), decryptable only by the holder of a shared symmetric key; opaque ciphertext to anyone else, so it is emitted automatically whenever a key is configured, no separate opt-in needed. Scoped to `"codename"` mode only: `true` mode already discloses the same identity in plaintext (nothing gained by also encrypting it), and `false` continues to emit no marker of any kind. A PR-active repo (`pr.enabled: true`) with a custom `codename.wordlist_path` configured must set this key explicitly before a new codename may be allocated (see `CodenameAttributionPolicyError`) -- a PR-disabled repo may still allocate from a custom wordlist without this setting, since it can never publish a marker. `false` — no marker at all; the fully anonymous opt-out. `true` — the full raw marker (worktree id, machine, session, head SHA); closed-circuit systems only, never a public repo. An unrecognized string value falls back to `false`, not `true` — a typo can't silently enable the raw-marker mode. `--no-attribution` can suppress any mode for one invocation. **Applies beyond the hidden marker too:** whenever this isn't exactly `true`, `create-pr` also hard-blocks publishing a *branch name* that itself carries the raw worktree id or machine name (the branch-name leak class, effort `pr-attribution-codenames` Phase 5) — run `attribution-audit` to check whether this repo's `head_pattern` is at risk under its current setting. |
| `required_body_sections` | list[string] | `[]` | Markdown heading names that must exist with non-empty visible content before `create-pr` may publish, for example `[Intent, Changes, Validation]`. Use `--body` or `--body-file`; hidden comments do not satisfy a section. |
| `automerge_label` | string | *(empty)* | **Review-vocabulary binding** for the `pr-*` command family. The label whose presence signals **merge consent** — the author's post-approval "auto-complete this" (applied by `pr-merge`). Empty ⇒ no auto-merge mechanism configured (the family declines rather than guessing a label). Example value: `auto-merge`. |
| `hold_labels` | list | `[]` | **Review-vocabulary binding.** Labels that **block** consent/merge — an explicit hold or a state needing author action (e.g. a rebase). Empty ⇒ nothing is treated as a hold. Example value: `[do-not-merge, needs-rebase, wip]`. |
| `wip_title_prefixes` | list | `[]` | **Review-vocabulary binding.** Case-insensitive PR-title prefixes treated as work-in-progress (never eligible for consent). Empty ⇒ no title is WIP. Example value: `["wip:", "[wip]", "draft:", "[draft]"]`. |
| `approval_required` | bool | `true` | Must a PR be **approved** before `pr-merge` requests auto-complete? `true` preserves the review-gated shape (a `CHANGES_REQUESTED` still always blocks). `false` suits a **self-complete** repo (we own the merge): eligible when simply *not* changes-requested — no approval vote needed. |
| `allow_stale_approval` | bool | `false` | Allow the latest approval to authorize `pr-merge` after the PR head changes only when the same provider endpoint observed the exact tracked current head before that approval was submitted, using the provider's server clock for both events. Every `create-pr`, `push-changes`, and manual `set-pr` association clears and reacquires this evidence; a post-approval mediated push therefore remains unapproved. Same-second, missing, malformed, endpoint-mismatched, or head-mismatched evidence fails closed. Providers do not expose a portable head-generation watermark, so repositories enabling this policy must require branch updates to use the mediated PR flow; an arbitrary out-of-band replay of a previously observed SHA cannot be distinguished generically. The `pr-status` / `pr-watch` payloads report `approval_stale` and `approval_stale_authorized`. |
| `dismiss_stale_reviews` | bool or `null` | `null` | Does **this repo's own** branch protection actually invalidate an approval when the PR head moves (GitHub `required_pull_request_reviews.dismiss_stale_reviews` / Gitea `dismiss_stale_approvals`)? `null` (default, unknown/unread) keeps the classifier's conservative behavior: a raw commit-SHA mismatch alone still denies an otherwise-live `APPROVED` verdict. `adopt` writes an explicit `true`/`false` here once a provider's live branch-protection read confirms the real setting. A confirmed `false` lets an approval survive a non-substantive head movement (e.g. a clean rebase with no content/patch-id change) instead of requiring a fresh review solely because the raw SHA changed (copilot-extensions#2060) — the provider's own `review.dismissed` signal (already read correctly for GitHub/Gitea) remains authoritative either way. Independent of, and layered under, `allow_stale_approval` above. |
| `squash` | bool | `true` | Auto-complete completion option (Azure DevOps): squash-merge. |
| `delete_source_branch` | bool | `true` | Auto-complete completion option (Azure DevOps): delete the source branch on merge. |
| `bypass_policy` | bool | `false` | Complete the PR **past** branch policies when requesting auto-complete (Azure DevOps). Needed for a default branch whose policy never auto-satisfies for our own PRs (e.g. a central governance **status** policy). Only set true where we are authorized to self-complete. |
| `bypass_reason` | string | *(empty)* | Reason recorded on the policy bypass. |
| `fork` | object | *(disabled)* | Role-aware fork-PR flow (see `efforts/2026/09/26 role-aware-fork-pr-flow/README.md`, GitHub-only). `{enabled, remote, owner}` — repo-wide default for whether `create-pr` publishes through a personal fork instead of a direct push; `push-changes` and a `create-pr` re-run then update a fork-headed PR's head on the remote and fork repo recorded when it was published, and refuse rather than push elsewhere if that remote is gone or now points at another repo (an older record without them: a PR branch found on `remote` and not on the repo's own remote). `enabled` (bool, default `false`); `remote` (string, default `"fork"`) — the local git remote name pointed at the fork; `owner` (string, default `""`) — override the fork-owner login used to build the `<owner>:<branch>` PR head (default: whoever the resolved token belongs to). Disabled by default — an unconfigured repo's push/PR flow is unchanged. |
| `roles` | map | `{}` | Per-**live-permission-level** overrides layered onto this `PRConfig`, keyed by one of `read` / `triage` / `write` / `maintain` / `admin` (GitHub's permission vocabulary). Each entry may set any of `reviewer`, `review_blocking`, `self_approve`, `merge_actor`, `fork` — omitted fields inherit the base `PRConfig` unchanged. Networked actor-specific surfaces (`create-pr`, `pr-status`, `pr-watch wait`, and `pr-merge`) resolve the caller's live GitHub permission and layer the matching role before classifying or acting. Empty (the default) keeps the single configured flow. Example: a conservative base can omit `merge_actor`, while `maintain` adds `merge_actor: submitter-direct`; conversely, a `write` override can explicitly clear an inherited self-merge actor. |
| `notes` | string | *(empty)* | Free-text, repo-specific guidance surfaced as an extra `Note:` line on every `pr_reminder()` (the "Reminder [...]" text every `pr-*` verb and `push-changes` already print). Exists because an agent interacts with PR config through `agent-worktrees repos get`/the `pr-*` verbs, not by reading this file's own comments — a comment explaining a non-obvious repo choice (e.g. why a bypass mode is `pull_request` and not `always`/`exempt`) never reaches a calling agent unless it rides along through a command's own output. Keep it short — one or two sentences. |

> **`pr.fork`/`pr.roles` confirmation gate.** When the resolved flow for a
> `create-pr` call needs a fork, it does **not** silently fork anything or
> push to an unexpected remote on the caller's first try for that repo+login.
> It returns `needs_confirmation: "fork_setup"` with a human-readable
> `message` — the calling agent relays this to the user, then re-runs
> `create-pr --confirm-fork` (or `confirm_fork=True`) once they agree. That
> confirmed call creates/verifies the fork (idempotent — a caller who already
> has one is untouched) and points the local `fork` remote at it.
>
> **This confirmation is durable, not per-call — but it is scoped to the
> login that actually authenticates, not merely the repo.** A successful
> confirmed call records the approval in the machine-local `forks.yaml`
> registry (see `fork_pr.py`), keyed by repo **and** the effective login
> (`fork_pr._resolve_fork_credential`, resolved **once** and reused for both
> the confirmation scope and the actual fork operation: an explicit
> `pr.token_command`/`token_env` binding first, else the repo's resolved
> account mapping only when a token can actually be minted for it, else the
> active `gh` account; an identity that cannot be resolved at all fails
> closed — never persisted or trusted). Every later `create-pr` call for
> that same repo **under the same resolved login** — any worktree, any
> session, on this machine — skips the gate automatically, since the
> underlying GitHub fork is a durable, account-scoped resource, not a
> per-worktree one. If the account mapping changes, ambient `gh` auth
> switches users, or a configured token rotates, the next call re-prompts
> instead of silently authorizing a different identity's fork/push.
>
> **`pr.fork` only supports the default GitHub authority (github.com)
> today.** The durable registry is keyed by repo+account, not by GitHub
> authority/host — so the same `owner/repo` slug could otherwise identify
> two unrelated repositories on github.com vs. a GitHub Enterprise host
> (whether pinned via an explicit `pr.api_base` or ambient `GH_HOST`), and
> reusing a confirmation across that boundary would silently authorize a
> fork/push against a different real repository. `create-pr` refuses
> `pr.fork` entirely whenever the EFFECTIVE authority (the same
> `pr.api_base`-then-`GH_HOST`-then-`github.com` precedence every other
> provider call uses) isn't the default host — before any registry lookup,
> so a confirmation recorded under github.com can never be silently reused
> once the effective authority later points elsewhere.
>
> **A repo can carry more than one confirmed account at once.** The registry
> key is `(repo, account)`, not repo alone — confirming under a second
> account (an operator switching which identity publishes a repo's PRs) adds
> a separate durable entry rather than overwriting the first, so switching
> back to the original account later does not re-trigger the gate either.
> Separately, when `pr.fork.owner` is explicitly configured, it
> deterministically overrides the owner login used to build the PR head
> (`<owner>:<branch>`) regardless of identity — `_ensure_fork_and_remote`
> still obtains the actual fork/remote (`clone_url`) from the authenticated
> provider first; the override only changes which login names the PR head,
> not which repository is actually forked/pushed to. If a stored
> confirmation's owner doesn't match that configured override, the gate
> treats it as a *different* approval and re-prompts rather than silently
> publishing under the newly-configured owner; a successful re-confirmation
> then updates the stored entry to the new owner. The same re-validation
> also applies with **no** `pr.fork.owner` override configured at all: if a
> stored confirmation's owner diverges from the fork owner the provider
> actually resolves live (a typo at `forks set` time, or a genuine upstream
> change), a silent skip re-prompts rather than trusting the stale stored
> value — only an explicit `--confirm-fork` this call proceeds regardless,
> and self-heals the stored entry to the real owner it resolved. A FAILED or
> inconclusive live owner lookup (e.g. a transient API error) ALSO fails
> closed, exactly like a genuine mismatch. The approved local **remote
> name** (`pr.fork.remote`) is likewise part of what was approved: if it
> later changes (including to an existing remote such as `origin`), the old
> approval is not reused either. It must also differ from the repo's own
> remote (`remote`): a fork's publication target is recognized by its remote
> name, so `create-pr` refuses a fork remote that shares the repo's.
>
> A repo can also be pre-approved once, ahead of any `create-pr` call — e.g.
> during machine/harness setup — with `agent-worktrees forks set
> <owner>/<repo> --owner <login>` (its `--account` defaults to the same
> resolver for the common account-mapping/ambient-auth case; a repo whose
> real config binds `pr.token_command`/`token_env` instead needs
> **`--token-stdin`** — piping that same token's value on stdin (never as a
> bare argv value, to keep it out of shell history and process listings) —
> so the pre-seeded entry's scope is derived from the token's own value,
> matching exactly what `create-pr`'s gate will compute for it; `--account`
> alone cannot reproduce that scope for an opaque token). Manage the catalog
> with `forks list` / `forks show <repo> [--account A]` / `forks remove
> <repo> [--account A]` (omitting `--account` on `remove` forgets every
> account confirmed for that repo; the gate asks again on that repo's/
> account's next call).

> **Configured profile vs. effective actor profile.** The base `PRConfig`
> always has a pure, network-free **configured profile**. `get pr-profile`
> reports that configured profile and never contacts a provider. Networked
> commands that make actor-specific decisions resolve an **effective actor
> profile** from the base config + live permission + matching `pr.roles`
> override. `pr-status` reports both (`flow.configured_profile` and the
> effective `flow.profile`) plus its resolution source; `pr-status --no-live`
> remains offline and reports the configured profile only.
>
> Permission lookup is fail-open to the configured base, not to a synthesized
> role. This makes fallback follow the repository's chosen safety posture: a
> conservative base remains non-self-merge when permission is unknown, while a
> legacy repo whose base itself is `pr-self-merge` preserves the historical
> fail-open behavior. A confident read-only permission demotes an otherwise
> unscoped self-merge profile for operational commands. Non-GitHub providers
> ignore `pr.roles` and retain their existing configured behavior.

> **"Request auto-complete" is the first-class concept; the label is an
> implementation detail.** `pr-merge` asks the provider to *auto-complete* the
> PR. On **gitea / github** the provider honors that by applying `automerge_label`
> (the review gate then merges). On **Azure DevOps** there is no label —
> the provider sets **native auto-complete** (`az repos pr update --auto-complete`
> with `squash` / `delete_source_branch` / `bypass_policy`), and a snapshot
> reports the `auto-complete` consent marker in its labels once set. So an ADO
> repo binds `automerge_label: auto-complete` (the abstract consent-marker name)
> and gets the full `pr-agent-merge` flow — no new flow shape.

> **Review-vocabulary binding (the "multi-machine system hook").** `automerge_label` /
> `hold_labels` / `wip_title_prefixes` — alongside the provider fields
> `provider` / `api_base` / `token_command` / `token_env` — are how a repo binds
> the provider-generic `pr-*` command family (`pr-watch`, `pr-merge`,
> `pr-status`) to its review backend. The plugin ships them **empty**: absent a
> binding the family is a no-op, never a crash. Verdict semantics
> (approve / request-changes) are provider-intrinsic, not a binding; a
> `review:*`-style status tag needs no binding — being neither the auto-merge
> nor a hold label, the classifier ignores it. See the `pr-command-family` effort in
> test-chamber.

Query configured (post-overlay, network-free) values at runtime:

```bash
agent-worktrees get pr-enabled    # true | false
agent-worktrees get pr-required   # true | false
agent-worktrees get pr-provider   # gitea | github | azure-devops (empty when off)
agent-worktrees get pr-profile    # configured/base profile; no provider read
```

See the `worktree` skill § PR Workflow for the end-to-end flow
(`create-pr` → open PR → review → merge → `finalize`).

---

## In-repo config — `<anchor>/.copilot-extensions/agent-worktrees/config.yaml`

A committed file carrying the repo's **own repo-level settings** — the base
layer, identical on every machine that checks out the repo. The schema is
**flat repo-settings**: the same per-repo keys as a `repos.<name>` block, but
**without** `anchor` / `worktree_root` (machine paths) and without a `repos:`
map. Any of these may appear:

```yaml
# <repo-root>/.copilot-extensions/agent-worktrees/config.yaml
default_branch: main
remote: origin
validate_paths: [src, tests]
service_paths: ["services/*"]
launch:
  linux: ["bash", "scripts/setup.sh"]
pr:
  required: true        # implies enabled; blocks direct-to-default-branch
  provider: gitea
  strategy: keep-alive  # default disposition after create-pr
profile_assignment:
  name: balanced-default
  mode: balanced-random
  armed: false          # committed config never arms, even if set true
  profiles: [cloud]     # may only narrow a user-owned pool
  eligible_lanes: [new]
```

- These settings are the **base**; a machine-local `repos.<name>` block
  overrides them per key.
- `profile_assignment` is trust-aware rather than a normal override: committed
  config may publish a named default-off template and intersect an already
  user-armed pool/eligible-lane set. It cannot arm assignment or introduce a
  profile absent from the user-owned pool. A malformed committed template is
  non-load-bearing while no user-owned policy is armed; if a user arms the
  policy, malformed repository defaults or restrictions fail validation before
  launch side effects.
- Omitting `pr:` leaves PR mode **off** (direct-push finalization) — appropriate
  for a repo with no automated reviewer.
- **Location:** the canonical path is
  `<anchor>/.copilot-extensions/agent-worktrees/config.yaml`. Legacy
  `<anchor>/.agent-worktrees/config.yaml` and the older single-file
  `<anchor>/.agent-worktrees.yaml` (`INREPO_CONFIG_FILENAME`, `pr:` only) are
  still read as fallbacks when the canonical file is absent. An explicit
  marketplace-specific overlay may further merge
  `<anchor>/.copilot-extensions/agent-worktrees/marketplaces/<marketplace-id>/config.yaml`
  on top.
- A missing or malformed file safely degrades to "no in-repo settings" — the
  machine-local + global tiers still resolve the repo.
- Committed-config probes preserve candidate priority and skip paths a fresh
  tree listing proves absent. Overlay and base reads within one config load
  share copied snapshots; a later config load, including a mutation-boundary
  policy revalidation, probes again rather than reusing that earlier answer.

---

## Global config — `<validated-registry-root>/config.yaml`

The **user-owned base tier**: machine-wide settings shared across **every**
project adopted by that registry root. Legacy/default operation uses
`~/.agent-worktrees/config.yaml`; namespaced operation uses the validated
cell plugin root. The installer **scaffolds it once when missing**, then **never
overwrites it** — not even with `--force` (which targets installer-owned
artifacts). Only a deliberate schema migration should rewrite it. Profiles are
user-authored.

It holds **only machine-wide top-level settings** — never per-repo settings, and
never a registry of repos or machines. (The full merged config for any repo is
computed on-demand by the loader; nothing materializes it here.)

```yaml
# ~/.agent-worktrees/config.yaml
srcroot: /home/me/src     # parent of your repos
machine: my-machine       # machine key (matches machines.yaml)
platform: wsl             # windows | wsl | linux

copilot_profiles:         # machine-wide backend profiles (Tab-cycle in picker)
  - name: cloud
    label: "Cloud (GitHub)"
  - name: alternate
    label: "Alternate"
    copilot_args: ["--model", "example-model"]

profile_assignment:
  name: balanced-default
  mode: balanced-random
  armed: true
  profiles: [cloud, alternate]
  assignment_label: cohort-a
```

| Key | Type | Meaning |
|-----|------|---------|
| `srcroot` / `machine` / `platform` | string | Machine-wide top-level defaults (overridable per machine-local). |
| `copilot_profiles` | list | Machine-wide backend profiles. |
| `profile_assignment` | map | Optional user-owned balanced assignment policy. |
| `auto_fast_forward` / `headless` | bool | Machine-wide top-level defaults. |
| `agendas` | map | Machine-wide `agendas.default` (`off`/`expected`). |
| `default_copilot_account` | string | Machine-wide default Copilot CLI login for repos with no explicit override (see the top-level keys table). |
| `copilot_identity_switch_enabled` | bool | Machine-wide master switch for the Copilot identity-enforcement feature. **Off by default.** |

A convention-adopted repo with its anchor in `~/.agent-worktrees/repos.yaml`,
its settings in the in-repo config, and machine defaults here needs **no**
`~/.{project}/config.yaml` at all.

---

## Related repos -- `<anchor>/.copilot-extensions/agent-worktrees/related.yaml`

A separate **committed, in-repo** file (a sibling of the in-repo `config.yaml`)
that records, **from this repo's point of view**, the OTHER repos relevant to
it. It is *directional* and *per-project* -- distinct from the global,
machine-wide `repos.yaml` registry. Keys reference **global-registry names**;
the file adds relationship + locus + delegate, plus the `ownership`/
`audience`/`ai_attribution` metadata below -- never checkout paths (those
still resolve from `repos.yaml`).

Managed by `agent-worktrees related ...`; see the **`agent-worktrees-related`**
skill (authoring the index) and **`working-cross-repo`** skill (using it).

```yaml
# <anchor>/.copilot-extensions/agent-worktrees/related.yaml
primary: example-web                  # the default/primary related repo
related:
  example-web:
    role: product                  # product|dependency|consumer|tooling|docs|sibling
    summary: "Primary product monorepo we ship changes to."
    doc: related/example-web.md       # narrative, relative to the selected related-config root
    locus:
      preferred: codespace         # local | machine:<key> | codespace | container
      machines: [dev6]             # boxes a *local* checkout is available on (optional)
      codespace: { repo: org/example-web-codespaces,
                   workspace_folder: /workspaces/example-web }   # cloud: any machine
      container: { repo: org/example-web-codespaces,
                   workspace_folder: /workspaces/example-web,
                   machines: [dev6] }                         # local fleet: dev6 only
    delegate: { via: agent-codespaces }   # agent-bridge | agent-codespaces | agent-containers | none
```

| Key | Type | Meaning |
|-----|------|---------|
| `primary` | string | The default related repo (`related resolve` with no name uses it). |
| `related.<name>` | map | One related repo, keyed by its **global-registry** name. |
| `related.<name>.role` | string | `product` \| `dependency` \| `consumer` \| `tooling` \| `docs` \| `sibling` (free-form; stored verbatim). |
| `related.<name>.summary` | string | One line: why the repo matters to this one. |
| `related.<name>.doc` | string | Narrative-doc path, relative to the selected related-config root (default `related/<name>.md`). |
| `related.<name>.locus.preferred` | string | Where work happens: `local` \| `machine:<key>` \| `codespace` \| `container`. |
| `related.<name>.locus.machines` | list | Machine keys a *local* checkout is available on (per-machine availability the per-platform registry can't express). |
| `related.<name>.locus.codespace` | map | GitHub CodeSpace hints: `repo` / `machine` / `location` / `workspace_folder`. Cloud venue -- usable from any machine. |
| `related.<name>.locus.container` | map | Local Docker dev-container fleet: `repo` / `workspace_folder` + a `machines` list scoping it to the fleet hosts. Local venue -- `machines` restricts where it runs. |
| `related.<name>.delegate.via` | string | How to hand off work: `agent-bridge` \| `agent-codespaces` \| `agent-containers` \| `none`. |
| `related.<name>.ownership` | string | Contribution/authority posture: `owned` \| `internal` \| `external`. Derived once at registration from the operator's own gh accounts + the remote; an explicit value always wins. |
| `related.<name>.owner` | string | Resolving operator account login (optional, set alongside `ownership`). |
| `related.<name>.audience` | string | Who can read what gets published here: `public` \| `internal` \| `private`. Orthogonal to `ownership`; drives the AI-attribution decision (see the `ai-attribution-audience-policy` effort). Never derived automatically; empty means unclassified. |
| `related.<name>.ai_attribution` | map | Optional per-repo disclosure override: `disclose_on_open` / `disclose_on_reply` (bool), each defaulting to the `audience`-derived policy when omitted. |

Reads degrade safely (a missing/malformed file yields an empty index); a bare
`name:` is a valid minimal link. The canonical base file is
`<anchor>/.copilot-extensions/agent-worktrees/related.yaml`, with legacy
`<anchor>/.agent-worktrees/related.yaml` fallback and an explicit marketplace
overlay at
`<anchor>/.copilot-extensions/agent-worktrees/marketplaces/<marketplace-id>/related.yaml`.
Writes emit only non-empty fields, except that explicitly empty `pr` and
`plugins` declarations (`pr: {}`, `plugins: []`) are retained to preserve
clearing of inherited defaults.

An active plugin may contribute a lowest-precedence related-repo fragment by
shipping `.agent-worktrees/related.yaml` in its payload. The active corpus is
resolved from the effective user plus adopted-project plugin configuration, so
copied plugins and live directory-marketplace plugins follow the same enabled
and identity-verified rules. Disabled or unresolved plugins contribute nothing;
the project and knowledge layers still replace relationship metadata wholesale.
If a higher entry omits `pr`, contributed PR defaults survive; an explicit
`pr` value replaces the lower related PR block without merging old target or
credential fields. Empty blocks clear the inherited PR defaults. The same
omission rule applies to `plugins`: omitting `plugins` retains lower plugin
selections, while an explicit `plugins` list (including `[]`) replaces them.
