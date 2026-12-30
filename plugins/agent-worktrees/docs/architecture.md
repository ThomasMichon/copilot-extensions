# Agent Worktrees -- Architecture

For the execution path, see [the worktree in an automated task](../../../docs/agent-lifecycle/worktree.md).
Worktrees can allocate a checkout before any Copilot process exists. The
[review snapshots](../../../docs/agent-lifecycle/review-snapshots.md) show
which records appear at allocation, launch and native session registration.

## Git and resident launch environments

The Git wrapper and checkout-anchor probe select an absolute executable through
the shared `plugin_resolve.git` resolver. `AGENT_GIT_EXECUTABLE` explicitly
selects an installation; invalid explicit selection fails rather than falling
back. Process PATH precedes Windows fresh user/system PATH and Git installation
registry fallbacks. Positive discovery is reused while the file remains present;
missing discovery is not retained forever. No Git command is retried after a
launch failure, timeout or unknown outcome.

The wrapper preserves binary output when binary input is supplied; diagnostic
`GitError.stderr` remains UTF-8 text with replacement for invalid bytes.

On Windows, future resident-monitor launches build a per-child fresh OS user
environment. Only explicit `AGENT_`, `COPILOT_`, mux, UV and Python runtime
selectors are overlaid from the launching context; stale PATH is not.
The explicit Manager root and non-secret `GH_CONFIG_DIR`/`GH_HOST` selectors
are also retained. The selected GitHub CLI directory is anchored and retained
alongside fresh OS PATH so account acquisition and bare-`gh` Git credential
helpers keep working with portable installations; unrelated launcher PATH
entries are discarded. Git is resolved before
refreshing the environment: portable process-PATH-only selections travel as
an absolute soft discovery hint, while explicit Git configuration retains its
explicit-selection semantics. A vanished soft hint can be rediscovered.
Path-valued relative Git selections are anchored before changing the child's
CWD; bare command names remain searchable. The existing credential and session-ID exclusions apply after that merge,
including values originating in the OS environment. The one-operation
`AGENT_CONFIGURATION_CONTEXT` report is also excluded after composition on
every platform. The resident must read current configuration, not retain its
installer's report. `COPILOT_EXTENSIONS_CONTEXT` remains intact because it
selects the installation cell; the configuration reader's existing cell and
operation-report checks are unchanged. Other POSIX inheritance is unchanged.
Contained tests retain their existing private roots/environment
rather than escaping into the production user's roots.

This changes dependency selection and launch context, not registration policy,
the wire protocol or runtime replacement authority. The native Git/Copilot
mapping model remains the governing intent; registration-policy work retains
its separate contributor and acceptance gates.

### Session event-log rotation and tgrep defaults

Copilot keeps a session's `events.jsonl` unbounded unless
`COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES` is set, and automatically starts a
per-checkout `tgrep` indexer on large repositories unless `USE_TGREP=false`.
Copilot launches planned by agent-worktrees default
`COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES` to `104857600` (100 MiB) when the
launching environment does not define it, and set `USE_TGREP=false` when the
launching environment does not define `USE_TGREP` and `agent-index` is active
for the launch (globally or in the target checkout's Copilot settings). When
`agent-index` is not active, `USE_TGREP` is left unset unless inherited or
configured. An inherited value (including an empty string, `0`, or `true`) is
carried into the launch plan unchanged so an existing tmux server receives it
instead of its own older value. Repository session environment and profile
environment entries override either value. agent-bridge applies the same
defaults to non-project local launches, which do not use this launch planner.
Sessions that are already running keep the environment they started with.

## Required-application New admission

An opted-in repository's `require_application_readiness` extends the existing
native New preflight after configured-knowledge validation, before allocation
and initial structured-request admission. Creation-time rechecking precedes the
started marker, preserving retained request/allocation identity through refusal.
Source-only allocation, existing-session and recovery paths remain unchanged.
An absent knowledge binding permits local New without a pair; an unresolved
explicit binding still refuses. Personal storage and claim-producing coordination
retain their independent gates, as described in the
[worktree lifecycle](worktree-lifecycle.md#creation-starts-from-freshly-resolved-repository-state).

For repositories with a native tool profile, admission uses the profile owner's
same prospective settings projection read-only. The anchor must already expose
that roster before Machines observes applications. A changed projection or
profile input refuses; native project registration remains the settings writer.
The checked input travels in the internal launch preflight through New's later
tool staging and projection refresh, which reject drift before settings writes.
An absent profile is also retained without introducing a registry/Git scan.

After New prepares the actual checkout, a second owner observation checks that
checkout's effective required roster before constructing a launch plan, retaining
the original checked profile input. This covers differences introduced by the
selected Git tree, local settings or paired preparation, including deferred
launch preparation. Refusal preserves the allocated worktree and existing
recovery protocol rather than allocating another New identity. Each observation
has its own bounded selection/read/cleanup budget; allocation and preparation
are not claimed to fit inside either observation's deadline.
Unconfirmed native cleanup is not an ordinary recoverable preparation refusal:
the original `OwnedCleanupError` escapes with its process/Job custody and retry
operation intact, annotated with the already-allocated worktree identity.

`application_admission` selects the existing Machines owner through validated
same-cell peer launch with retained build identity or the legacy owner's exact
completed interpreter. It reads support from that selected runtime, then
consumes only the existing read-only required-module conductor result for the
exact source repository. Caller-owned timeout/stream/cleanup bounds apply;
unavailable, malformed, incomplete or changed observations refuse. No payload
version or PATH command certifies support, and no repair or authentication
operation runs. The [configuration contract](config-reference.md#required-applications-before-new-authoring)
owns adoption, rollback and remediation; Machines retains inventory, module
classification, readiness and restart truth. The capability-qualified
caller-owned read keeps POSIX probes in the enclosing native group rather than
separate sessions; the outer owner settles that complete lifetime before return.
Standalone Machines observation and explicit repair retain their existing owners.

## Related/config acquisition reports

The existing value APIs retain their signatures, return shapes and fallback
behavior. Optional in-process report siblings share the same acquisition path:
`related.read_related_report`, `related.read_related_grafted_report`,
`related.installed_plugin_related_anchors_report`,
`related_cli._related_config_source_anchors_report`,
`config_sources.config_source_anchors_report`, `config._load_yaml_safe_report`
and `config._load_config_d_report`. `config.load_machines_yaml_report` observes
the original machine-registry load, not a second acquisition. They add no CLI
syntax or JSON fields.
Machine-overlay reports borrow the machine-config owner's failure-aware lookup
and link-following marker classification; lookup/stat errors are not absence.
Report-mode related entry conversion failures retain healthy peers and surface
uncertainty. Legacy entry conversion exceptions still propagate unchanged.
Related/config source reports use one purpose-owned, link-following stat
classifier rather than inferring absence from error-suppressing boolean probes.
Missing candidates, confirmed incorrect kinds and failed lookups remain distinct.
Manifest layout/identity and path-resolution fallbacks retain encountered
uncertainty alongside available values; fallback keys are not stable witnesses.
Default-base reports also borrow the existing state-root owner's single Git
lookup result: lookup exceptions, ambiguous nonzero exits and empty successful
output retain uncertainty even when a default anchor remains available. A
positive explicit base bypasses that lookup; no Git execution policy changes.

Each `AcquisitionReport[T]` contains the legacy available value, a named
operation scope, ordered source observations and `ScanAuthority`/`Finding`
diagnostics. Authority describes logical coverage of that operation only:
a complete empty result and confirmed absence differ from an unreadable,
malformed or partially acquired result. Valid peers remain available alongside
uncertainty. Activation and drop-in entry statuses are retained even when the
owner's overall scan is complete. A drop-in's last-known contribution remains
available data, explicitly marked retained, not a fresh confirmed positive.
Observations project only status/provenance metadata, not configuration bodies;
new YAML parse diagnostics name the error class rather than quoting contents.
Owner findings retain their reason/status/provenance fields; unstructured
detail is omitted because owner parse exceptions can contain private bodies.

The report siblings do not re-read inputs after calling a legacy API, hash
inputs, introduce a cache, or decide policy. Related overlays retain ordered
whole-entry replacement for relationship metadata and ignore plugin-provided
primary markers. Omitted `pr` and `plugins` fields retain lower defaults;
explicit `pr` blocks or `plugins` lists, including empty ones, replace them. Explicit
filesystem plugin discovery retains its compatibility glob; its report exposes
unobserved directory-membership authority rather than claiming that a successful
glob establishes completeness.

These operations select config sources, not checkout paths, so their path tag
is `not-resolved`. CLI consumers still use registered `local_path` only; the
resident's existing `resolve_path`/srcroot fallback is separate and unchanged.
Any future root-fact consumer must bind its actual resolution mode.

Every report keeps `reusable = false`, explicit `missing_coverage` and
`reuse_blockers`. Full `load_config` and committed/default-branch in-repo
acquisition closure and the stable owner-produced input frontier are not yet
available through these reports. A COMPLETE operation is not global discovery
completeness, stability, authorization or permission to reuse facts. No hook or
protected-write consumer is migrated by this provider-first expansion.

Full-config reports also observe the original execution-machine selection:
ordered config-source anchors, short-circuited registry candidate checks,
the selected resolver and its original registry callback. Failed legacy
boolean presence checks remain uncertain, not confirmed absence. Originally
suppressed registry failures retain type-only diagnostics, and fatal errors
still propagate unchanged. The no-registry fallback delegates to the existing
machine detector and stays indeterminate without selected-callback provenance.
Replaced callbacks remain opaque even when they
restore the original function during execution. Completion describes only
the selection decision; delegated source/registry frontiers stay opaque and
the report remains non-reusable. No additional discovery or callback replay
is performed to construct these observations.

Machine-registry outcomes retain the existing boolean probes, ordered overlay
selection, canonical-over-legacy merge, parser and normalization calls. False
legacy probes remain uncertain; they do not prove absence. Overlay failures
that were already suppressed retain type-only diagnostics, while fatal parser
and normalization exceptions propagate unchanged. The callback selected before
its arguments or execution is qualified even if it restores or rebinds the
public seam. Available empty data remains empty. Delegated document acquisition
and config-source selection remain opaque; a successful original load is not
proof that those child frontiers are complete or stable. No file is re-read,
hashed or parsed merely to produce the report.

This realizes the harness-guidance vision's reusable-facts/current-decisions
separation at the acquisition boundary and follows the circumstantial-hook and
resilient-registry patterns without claiming their full frontier qualification.

## Concurrent PR publication

### Unpublished creation retries

A failed pre-publication rebase retains one `creating` PR entry. Retrying the
same branch, provider and repository reuses that entry, including its stable
ID and frozen attribution decision, even with `create-pr --new`. Interleaved
attempts search the full owning record for a unique same-head association.
A successful resumed publication refreshes that entry's opening timestamp so
subsequent no-selector updates target it, without changing unrelated attempts.
Only an entry
without any provider identity, publication lease, destination or observed-head
evidence qualifies. It still follows fresh-publication rebase and absent-ref
checks; this is not authority to rewrite an existing remote head.

Different requested branches retain separate entries. Published or partially
published attempts retain the existing lease and ambiguity guards. If an older
version already left a duplicate, inspect `pr-status --all --no-live --json`
before correction. Empty fields alone do not prove an attempt never published.
The [local creation cancellation owner](pr-creation-cancellation.md) admits only
an exact, durably qualified reservation and retains ambiguous legacy attempts.
Never edit the ledger or close a numbered association merely to satisfy
publication ownership.

### Transport boundaries

The clone-wide `agent-worktrees-publish.lock` protects shared remote
configuration and destination verification, not the duration of a push.
Publication captures the expanded, verified push URL under that lock, then
releases it before authentication, pre-push hooks, and network transfer.
Transport uses a unique process-local remote with captured push-URL overrides;
authentication uses that destination rather than resolving the mutable remote
name again. Per-command URL rules prevent a later rewrite
rule from redirecting the captured URL. A temporary pre-push forwarding hook
executes the resolved original hook with unchanged stdin, URL and environment,
and its original logical remote as `$1`, preserving remote-scoped validation and
failure propagation. Both its fetch and push URL lookups are pinned to the
configuration snapshot. No remote is persisted or repointed. The temporary remote
has no fetch mapping, so Git cannot race the guarded tracking refresh.
Remote-scoped receive/upload-pack, proxy/auth method, remote-helper, mirror and push
options are captured with the destinations and reproduced for transport.
A changed fork identity before capture
is still refused.

Ordinary incremental publications on unrelated branches can overlap at transport.
Explicit `--rewrite-pr` retains its outer publication/installation authority
locks through transport because destructive ownership changes remain serialized;
the ordinary transport concurrency guarantee does not apply to that path.
Same-branch updates retain their lease and ownership checks. Only explicit
rewrites of a verified, exclusively owned worktree-scoped head send `--force`
without a lease. All pre-push hooks and bounded process-tree timeouts still apply.
After a successful push, a short locked refresh preserves remote-tracking refs
only if the named remote still matches the captured destination; a remote
repoint never credits the old push to the new repository.
For unleased force pushes, transport and tracking refresh use the same source
commit ID, resolved before the push if the source is symbolic.
Captured nonblank URLs and local-path identities retain their exact whitespace.
Quoted temporary configuration preserves logical remote names containing `=`
for forwarded hook lookups. The post-push probe
has a 30-second deadline, and its best-effort refresh waits at most one second
for the configuration lock, independently of the push timeout.
Published-ref probes use the same injected-credential then plain-helper fallback
as pushes, with a 30-second bound per attempt. Tracking is refreshed only while
both the named fetch and push destinations still match their snapshot.
Tracking refresh uses compare-and-swap and never rolls back a newer published
tip. A refresh failure is reported as a post-push warning, not a false claim
that the already-successful remote update failed.
Stale-lease fast-forward recovery probes the same captured destination, retaining
the upstream exact-lease rewrite guards. Probe timeout warnings name the
operation and deadline without exposing credential-bearing command arguments.
Positive exact/wildcard fetch mappings are applied only after negative fetch
exclusions, preserving deliberately untracked namespaces.

## Two-Layer Design

```
Plugin layer (Copilot CLI)              Runtime layer (Python CLI)
  plugin.json                             ~/.agent-worktrees/
  hooks.json  -- preToolUse/sessionStart/     versions/<v>/    Python venv slots (immutable)
                 sessionEnd hooks             current-version  marker -> active slot
  skills/     -- skills loaded                payload-dir       installed payload pointer
                 into every session           bin/             launchers, hook shims, guards
  extensions/ -- live-pulse sidecar
                                              projects.yaml    registry of adopted repos
                                              repos.yaml       repos registry + source roots

                                            ~/.{project}/      per-project config + state
                                              config.yaml      repos, machine, launch commands
                                              worktrees/       per-worktree tracking YAML

                                            ~/.local/bin/
                                              {project}        binstub (Windows: .cmd)
                                              agent-worktrees  CLI tool
```

The session-start stale-runtime fallback defers legacy reconciliation only while
the engine's `stage-update` owns a fresh `updater.lock` (PID plus start time,
120-second lifetime) and the owner is live on the selected runtime interpreter.
Worktree Manager's launch wrapper drives this stage; an installed Manager,
configured root, successful version probe, completed stage, or cached
`skipped: locked` result alone does not suppress recovery. Missing, expired,
invalid, dead-owner, or unverified-process ownership falls through to the
existing fallback. This read-only check neither starts nor repairs a service.
During live stage ownership only `bootstrap-check` and `provision-check` are
omitted; project hooks, session/nudge registration, and anchor hygiene still
run with reconciliation/provisioning opt-outs scoped to their child environment.
Process identity uses the existing runtime helper on Windows and Linux and
Darwin's native `proc_pidpath` on macOS; unavailable native probes preserve
recovery rather than treating driver installation as proof of ownership.

The **plugin** installs via `copilot plugin install` and provides skills, hooks,
and the live-pulse extension to Copilot CLI sessions. The **runtime** installs
via init/install scripts (`init.ps1`/`init.sh` → `install.{ps1,sh}`), or via the
global binstub's first-use `provision` fallback, and provides the
`agent-worktrees` CLI, session launchers, and per-project binstubs.

### Consolidated `sessionStart` and hot-path boundaries

`agent-worktrees` owns the single runtime `sessionStart` hook across the
`copilot-extensions` marketplace (`scripts/hook_client.py`):

- **Lifecycle binding and 16 KiB guidance budget:** `hook_client.py` binds the
  managed session and writes `agent-worktrees`' own session guidance within a
  16 KiB cap (`fit_guidance_budget` trims trailing prose while preserving the
  command catalog, machine context, and launch marker).
- **Static catalog & launcher consolidation:** `session_catalog_consolidator.py`
  materializes `$SESSION_STATE/.local/bin` launchers across active plugins and
  writes the consolidated index in process. The seven individual static
  catalogs are emitted only in compatibility mode.
- **Concurrent cached/live dynamic sibling guidance:** `session_dynamic_guidance.py`
  runs enabled sibling `write_session_guidance.py` writers post-lifecycle inside
  the remaining hook budget using launch-private staging, lock-serialized
  publication, launch-owner verification, strict source-qualified
  `enabledPlugins` + `trustedFolders` activation, `perf_counter()` outer-cutoff
  deadlines, and identity-checked process-tree cleanup. Use `related resolve`
  for Codespaces delegation and `agent-ssh session-snapshot --json` for local
  profile evidence on demand. Neither populates a session instruction file.
  `agent-index` serves warm starts from `<runtime-root>/dynamic-guidance-cache/` with zero
  subprocesses; live-state plugins (`agent-dispatch`, `ai-attribution`) bypass the outer cache. Handoff continuity uses
  plugin rules, not a sibling writer.
- **Helper publication parity:** every script deployed into
  `~/.agent-worktrees/bin/` must stay synchronized across `install.ps1`,
  `install.sh`, `src/agent_worktrees/installer.py`,
  `scripts/runtime_install_publication.py` (`HOOKS`), and
  `scripts/uninstall-profile.json` (`bin_entries`), enforced by
  `tests/test_session_dynamic_guidance.py`.
- **Hot-path lock & shutdown-budget requirements (ongoing convergence):**
  shared-data locks in `status-monitor` and background reconciliation are
  required to protect short state transitions only—never Git commands,
  subprocesses, or directory walks (snapshot under a short lock, compute
  lock-free, commit atomically; dedicated singleton/cutover leases stay
  separate)—and persistently failing worktree classifications must be cached
  and backed off so `preToolUse`, `postToolUse`, and `sessionEnd` hooks are
  not starved into `state-lock-busy` errors or 1.5 s shutdown-budget aborts.
  Current legacy paths such as pane reconciliation under `state_lock` and
  cold-Python `sessionEnd` teardown remain active convergence targets.

### Installation-cell runtime selection

The payload-local `agent-worktrees` command resolves installation governance
before selecting a runtime. Legacy/default/false policy keeps the established
`~/.agent-worktrees` root. An explicitly active, validated installation context
selects that cell's plugin root instead, and first use provisions the versioned
runtime, markers, wrappers, and deploy manifest only beneath that root. Invalid,
foreign, inactive, or governance-blocked context fails without falling back to
the legacy runtime. The session-start bootstrap hook stands down whenever an
explicit context is present so it cannot recreate legacy state before the
payload command validates the selected cell.

The global `config.yaml`, `projects.yaml`, and `repos.yaml` files form one
coupled registry boundary. Legacy/default operation keeps all three beneath
`~/.agent-worktrees`; an explicit context validates the exact agent-worktrees
payload and selects the cell's plugin root for all three. Ambient runtime,
home, plugin-root, or per-file override variables cannot independently select
a cell, and invalid or foreign context never falls back to the legacy files.
The same selected root owns runtime manifests, version slots, wrapper support,
logs, pivots, monitor state, and other plugin-global mutable artifacts.

Per-project config and agent-worktrees tracking/session records now follow the
same installation boundary. Legacy/default operation preserves
`~/.{project}`. A namespaced project resolves its registered remote to a stable
repository ID, validates `<cell>/repos/<repository-id>/identity.json`, and uses
that repository's `agent-worktrees/` child for `config.yaml`, worktree records,
histories, and session bindings. Aliases for the same normalized remote share a
repository ID, while the same repository in another cell remains isolated.

Project binstubs remain global but route every invocation through their pinned
payload before runtime or launcher selection. Their shared ownership receipts
and locks remain beside the shared `~/.local/bin` command space and bind the
validated marketplace installation identity, so independent cells cannot
arbitrate the same command under separate locks. Leases, service identity, and
the host-owned `~/.copilot/session-state` database remain separate later
boundaries. Namespaced activation remains opt-in and clean-room-only during the
migration.

## Installed Layout

After full installation and project registration:

```
~/.agent-worktrees/                 # Legacy/default runtime + registry root
  versions/<v>/                     #   Immutable per-version venv slots
  current-version                   #   Plain-text marker -> the active slot
  bin/                              #   Shell wrappers & consolidated hook runtime
    hook_client.py                  #     Lifecycle & policy hook client (16 KiB guidance budget)
    session_catalog_consolidator.py #     Single-hook static catalog & $SESSION_STATE/.local/bin consolidator
    session_dynamic_guidance.py     #     Concurrent cached/live dynamic sibling guidance runner
    *guard.py                       #     preToolUse guard scripts
  dynamic-guidance-cache/           #   Bounded per-(plugin, version, cwd) TTL cache for repo/machine guidance
  projects.yaml                     #   Registry of adopted projects
  repos.yaml                        #   Repos catalog + source roots
  pivots/                           #   Cross-plugin picker pivot manifests
  deploy-manifest.json              #   Provenance (commit, timestamp)

~/.copilot-extensions/marketplaces/<id>/plugins/agent-worktrees/
                                      # Namespaced runtime + registry root
  config.yaml                         #   Machine-wide defaults
  projects.yaml                       #   Registry of adopted projects
  repos.yaml                          #   Repos catalog + source roots

~/.copilot-extensions/marketplaces/<id>/repos/<repository-id>/
  identity.json                       # Stable normalized-remote ownership
  agent-worktrees/
    config.yaml                       # Cell-local per-project config
    worktrees/                        # Cell-local tracking/session records

~/.{project}/                       # Per-project config + state
  config.yaml                       #   Machine, repos, launch commands
  worktrees/                        #   Per-worktree tracking
    {worktree-id}.yaml              #     status: active|pushed|complete|finalized|orphaned

~/.local/bin/                       # Binstubs on PATH
  agent-worktrees{.cmd}             #   CLI tool
  {project}{.cmd}                   #   Project launcher (one per registered repo)
```

### Registry paths -- home-relative resolution (invariant)

Anchor paths in `repos.yaml` are stored **per-platform** (`windows` / `wsl` /
`linux`) and **may be home-relative** -- the WSL test-chamber anchor, for
instance, is registered as `~/src/test-chamber`. Because `pathlib.Path` does
**not** treat a leading `~` as special, every consumer **must** read a registry
path through **`RepoEntry.local_path(plat)`**, which calls `os.path.expanduser`
(a no-op on already-absolute entries) -- never `entry.paths[plat]` raw.

This is load-bearing for **CWD->project discovery**: `_anchor_for_project`,
`config._resolve_anchor_from_registry`, and `_reverse_lookup_project`'s repos
fallback all compare a candidate anchor against the git top-level of CWD. A raw
`~/…` value fails `Path(...).is_dir()` and, once normalized, joins the literal
`~` onto CWD -- so the repo silently fails to resolve from its own checkout and
every command demands `--project`. Regression once shipped this way (#4190,
fixed in 1.5.3-dev352); guarded by `test_local_path_expands_home_relative`
(repos) and the home-relative reverse-lookup / anchor tests (context
resolution). Corollary: general `agent-*` commands resolve context **only** from
CWD / `--project`, never from environment variables -- only session
hooks/extensions consult the session-binding env (see
`project-scoped-invocation` pattern).

## The Worktree Record -- Single-Writer Contract (invariant)

The per-worktree tracking YAML (`worktrees/{id}.yaml` in the resolved project
state directory; `~/.{project}/worktrees/{id}.yaml` in the legacy layout) is the
**ground-layer state** of the agent fabric (see the `agent-fabric` vision in
this repo's `visions/`). Two invariants keep the layers composable -- *enhancing,
never overriding* one another -- as new orthogonal fields accrue on the record
(the `interface`/`origin` marks, the `follow_up`/`summary` disposition, the
optional `active_effort` focus, ...):

1. **Single writer, load-then-save only.** Only **agent-worktrees** writes the
   record, and only via `tracking.load_record()` -> mutate -> `tracking.save_record()`
   (or `create_new_record()` for a *brand-new* worktree). `save_record()`
   serializes **every** field the dataclass carries -- including ones the calling
   code never set or doesn't know about -- so a writer that only cares about, say,
   `resume_count` (`mark_resumed`) or `status` (`update_status`) **preserves the
   disposition and marks untouched**. A writer must **never** rebuild a fresh
   `WorktreeRecord` over an existing file, nor raw-rewrite the YAML: either would
   silently drop fields it doesn't model.

2. **Higher layers read, derive, and coordinate -- they do not write it.**
   agent-bridge (coordination) and agent-dispatch (delegation) reach the record
   **read-only**, through `agent-worktrees list --json` / `get` / `resolve --json`;
   they never open the YAML for writing. agent-dispatch keeps its *own* state
   (`worktree_focus`, `latest_progress`) in its *own* store
   (`~/.agent-dispatch/tasks.db`) and **derives** cross-layer answers at read time
   rather than storing a second copy on the record. This is the vision's
   *derive-don't-duplicate / single-owning-layer* rule made concrete.

**Enforcement.** Any new writer -- in this plugin or a converging higher layer
(e.g. a future agent-dispatch `status` write-through) -- must go through the
`load_record -> save_record` path (or, better, the `agent-worktrees status`
verb), so the round-trip preserves every overlay. A forward-compat guard test
(`tests/test_tracking.py::TestForwardCompatContract`) asserts that a load->save
by a writer that touches only one field leaves all other overlays intact; if you
add a field, extend that test.

Full-record saves also compare the loaded receiving ledger, repository,
worktree ID, checkout path, branch and start time with the current record before
replacement. A stale snapshot cannot overwrite a different subject merely
because its machine labels still match. This evidence is transient, refreshes
after a successful save, and permits deliberate edits to a freshly loaded
subject. The existing creation-nonce, receiving-allocation, relocation and
machine-identity fences remain independent; this check does not authorize an
allocation transfer or change the persisted identity format.
Ledger spellings use the same lexical absolute-path key as the write lock;
the original loaded path remains available for lookup. Start timestamps are
quoted on write so YAML inference cannot change UTC spelling or precision
between a cached snapshot and an uncached read.

[Committed-save notifications](committed-save-notifications.md) describes the
bounded optional capture and after-all-record/pair-holds delivery boundary.
It does not make canonical persistence and observation history atomic.

### Profile assignment state

Balanced profile assignment follows the same single-owner rule with two
coordinated, bounded views:

- `~/.<project>/profile-assignments.json` is the atomic per-project allocator
  ledger. It owns the installation seed, current shuffled bag,
  generation/position, token-keyed pending assignments, one-shot token
  retirement, eventual `bound|abandoned` disposition, and terminal-history
  compaction. Live pending assignments are never evicted, so the ledger may
  temporarily exceed its history limit until bind or expiry makes entries
  terminal.
- `WorktreeRecord.profile_assignments[]` is the record-local status view. It
  carries the neutral assignment identity needed by `list --json` and
  `list-sessions --json`; a monotonic `profile_assignment_revision` prevents an
  unrelated stale record writer from rolling it back. Reflection is also
  disposition-monotonic for one assignment identity: once the record mirrors
  `bound` or `abandoned`, a delayed pending retry cannot replace it. Ordinary
  worktree rows expose only the current bound head-session assignment. The
  bounded history and latest terminal/pending entry are available on the explicit
  `list --json --profile-assignment-history` detail surface, keeping Picker
  polling constant-size. The record never stores the launch token.

Allocation is locked across processes and persisted before launch. The selected
profile is then passed to the ordinary launch planner as a `CopilotProfile`;
there is no model/backend branch in the allocator. The launch environment
carries only the opaque assignment token. `register-session` binds that token to
the actual Copilot session id, retires the capability, and updates both stores.
A retry finds the same pending token/generation key; expiry records `abandoned`
without returning the bag position to the pool. Handoff assignments retain the
neutral predecessor session id, while the eventual `session_id` is the
successor link. Lazy maintenance returns before locking when no ledger exists
and persists only actual expiry or terminal-history compaction. Cache-only and
coalesced-cache-hit list paths skip maintenance entirely.

Assignment state is an optional lifecycle enrichment, not a prerequisite for
worktree creation, launch, session registration, activity logging, context
emission, or status setup. Unsupported/corrupt state and lock contention warn
and retain the concrete ordinary default/manual profile already selected by the
launch path. The same fallback applies to assignment-excluded launches,
unassigned pre-feature sessions, and persisted assignments whose profile is
unavailable on the current machine. Invalid armed user configuration remains
fail-closed before any worktree mutation, including explicit-profile, recovery,
and other assignment-excluded launch classes; malformed repository-only
default-off templates remain non-load-bearing.

### Two status registers: asserted disposition vs. derived pulse

The status core carries **two complementary registers**, deliberately kept in
**separate homes** so they can never be faked from each other (the `agent-fabric`
vision's *disposition-is-asserted / pulse-is-derived* behavior):

1. **Durable disposition (asserted).** The `follow_up` / `summary` / `paused`
   overlay on the worktree **record** (above). High-signal, slow-moving: the
   agent *asserts* it via `agent-worktrees status
   --follow-up|--resolved|--paused|--unpaused`. It is the single-writer YAML.
   Only `follow_up` feeds the prune verdict; `paused` never gates pruning or
   any other lifecycle gate. It is a scannable marker in the Picker's title
   (a `⏸` glyph) and the `status --json`/`list --json` payload -- the plain
   `status`/`list` **tables** still render the unmarked title, same as every
   other JSON-only field. Setting it does stamp `status_note_at` like the
   other two fields, so it affects nudge-freshness/glance-ordering the same
   way a `--summary`/`--title` write would.
2. **Live pulse (derived).** A per-session **sidecar** (`substatus.json` in the
   Copilot `session-state/{id}/` dir, beside context-handoff's `context.json`),
   written by the agent-worktrees **live-pulse extension**
   (`extensions/agent-worktrees/extension.mjs`) from the ephemeral
   `assistant.intent` event stream (root agent only). Low-signal, fast-moving,
   **zero agent effort**. The picker maps it to a worktree by session cwd and
   renders it as a dim, expiring line; it is dropped once stale.

**The pulse is never written to the record and never sets `follow_up`.** It is a
read-time display signal only (`sessions.SessionContext.live_intent`), so it
cannot corrupt the durable disposition or the single-writer contract. A stale or
idle pulse greys and then disappears; only the asserted disposition persists.

`active_effort` is an optional identity input to the durable disposition, not a
new register. It carries one repository-relative README path plus a declared
participant/slice. The `effort-focus` CLI is the sole writer: it validates the
authoritative worktree checkout, containment and reparse safety, effort
shape/status, declared slice, and cross-worktree uniqueness under locks. An open
binding persists `follow_up=true`; reads additionally derive the same
`follow_up`/`summary` surface and contribute one bounded pointer to the existing
record-first history digest. Bind and completed release verify the authoritative
Git root, while read paths re-inspect containment under the recorded worktree
path and stay silent on failure. A closed, stale, or unavailable pointer
contributes no session orientation.

## The Picker render flow -- never block on cross-process/IO (invariant)

The Picker is a Textual TUI: a **single event-loop thread** drives every repaint,
key handler, modal-dismiss callback, and `set_interval` tick. **No cross-process
call (a subprocess: `agent-dispatch`, `git`, `ssh`, an `agent-worktrees --json`
verb, a mux/session liveness probe) and no blocking IO may run *on* that thread.**
A single blocking call there freezes the **entire** UI for its full duration
(actions carry a 30s timeout), which reads to the operator as a crash -- e.g. a
`steer submit` on Confirm, or the authoritative mux-liveness re-verify when the
Actions menu opens.

The rule is therefore **always-async from the render flow** -- and, on top of it, a
UX rule: **always transition to the next component immediately; show cached content
with the shared spinner while the background load completes; then update in place.**
Never block, and never leave a control that looks like it did nothing.

- **Data plane -- already async.** Fleet enumeration and per-machine reads run on
  the `LiveLoader`'s background daemon threads (and `RegisteredPivotRuntime.ensure`
  for pivot lists); the loop only ever reads the *current snapshot*
  (`loader.records()`) and repaints, so a slow or hung remote never stalls a
  keystroke. The `_tick` (0.1s) pulls the latest snapshot; the loader resolves
  underneath.
- **Control plane -- route through `_run_bg`.** Every action that shells out --
  the pivot/form **submit** (`_run_pivot_form_submit`), pivot verbs
  (`_run_task_action`), contributed **worktree** actions (`_run_wt_action`) and
  **config** sections (`_run_config_section`) -- hands the blocking call to
  **`PickerScreen._run_bg(label, work, done, *, quiet=False)`**. `work()` runs on a
  daemon worker thread; the UI update `done(result)` is marshalled back onto the
  event loop via the screen's **`Inbox`** (`inbox.py`), never a raw
  `app.call_from_thread` (see "The Inbox: the one sanctioned marshalling path"
  below). The handler returns instantly; while it runs the **footer shows the
  shared animated spinner** (`SPINNER` braille, driven by `frame`) + the action
  label via `_busy_label` -- never a static line, so no action looks inert. Pass
  `quiet=True` when a *different* surface already shows the load state (see below).
  Progress-reporting actions use the analogous streaming worker (`run_action_stream`
  + the ProgressScreen).
- **Open-first, spinner, refine (menus & any load-gated component).** A component
  that needs a fresh cross-process probe **opens immediately from cached state**,
  shows the **same spinner** while the probe runs off-thread, and **updates in
  place** when it lands -- it never waits (frozen or blank) for the probe first.
  The worktree **Actions menu** is the reference: `_open_submenu` opens the
  `SubMenuScreen` at once from the record's current (bulk-derived) liveness (the
  verbs are already actionable); a cheap `stat` decides whether an authoritative
  `verify_worktree_active` re-verify is warranted; if so it runs via
  `_run_bg(..., quiet=True)` while the modal shows its **footer spinner**
  (`SubMenuScreen(loading=True)`), and `_refresh_wt_submenu` -> `refresh_actions`
  **refines the verb set in place** (dropping the spinner) when it completes. Cached
  verbs are correct in the overwhelming majority of cases; the refine only corrects
  edge liveness (e.g. a bare orphan), so nothing the operator can pick is a dead
  button.
- **Cheap in-process work stays inline.** Pure, record-driven computation (verb-set
  gating via `_session_action_verbs` / `_wt_submenu_verbs`, menu assembly,
  formatting) and a single `stat` (e.g. "does this worktree have a tracking
  record?") are fine on the loop -- only *cross-process* and *blocking IO* must be
  offloaded.

**Enforcement / when you add a feature.** Any new key handler, action, or
menu-open that reaches a subprocess or blocking IO must go through `_run_bg` (or a
dedicated daemon worker via `background.run_background`), never call it inline --
and any load-gated *component* should open-first + spinner + refine rather than
wait. Two regression tests gate a runtime/probe that blocks on an `Event`:
`test_steer_submit_is_offloaded_off_the_render_flow` (Confirm returns without running
the submit inline) and `test_actions_menu_liveness_verify_is_offloaded` (the Actions
menu is open + `loading` immediately, then refines in place when the gate releases).
If you add a blocking edge, add the equivalent offload + assertion.

### The Inbox: the one sanctioned marshalling path

Before `inbox.py` existed, two independent, hand-rolled marshalling
mechanisms coexisted in the Picker: the data-plane's `LiveLoader.records()`
snapshot pull (above), and a push-based `_run_bg`/`app.call_from_thread`
pattern that several call sites (`_run_bg`, `_apply_from_worker`, the
setup-reload worker, ...) each reimplemented slightly differently --
subtly different thread-safety, error-handling, and cancellation bookkeeping
in each. Textual gives no forced single-threaded runtime guarantee and no
guaranteed non-blocking IO of its own; nothing prevented a new push-based
call site from hand-rolling its own variant, each a fresh place to get it
wrong (see the `#5220` setup-reload diagnosability bug for a concrete
instance).

**`Inbox` (`picker_tui/inbox.py`) is now the only sanctioned way for a
background thread to hand a UI update back to the render flow.** Any
producer that spawns a thread or otherwise runs off the event-loop thread
must address its result into a named slot -- `inbox.post(slot, value)` --
never call `app.call_from_thread` (or hand-roll an equivalent wake) itself.
The owning `PickerScreen` drains its `Inbox` once per render opportunity
(`_tick`, and immediately on the `InboxUpdated` message the first post in a
batch queues) and applies everything pending in **one batched pass** --
multiple posts to the same slot between two drains coalesce to the single
latest value, so a fast-moving producer never queues one apply per post.

- **Why `post_message`, not `call_from_thread`.** Textual's own
  `App.call_from_thread` *raises* `RuntimeError` when called from the app's
  own event-loop thread (or before the app is running) -- a real footgun for
  a primitive meant to be callable from anywhere, including synchronously
  from a producer that sometimes short-circuits inline, or a unit test with
  no running event loop at all. `MessagePump.post_message` is
  unconditionally thread-safe and never raises on the caller's thread
  identity, which is why `Inbox` uses it as its wake mechanism instead.
- **The home-thread shortcut.** `Inbox` remembers the thread that
  constructed it (normally the render/event-loop thread). A post from that
  same thread drains and applies **immediately** rather than merely queuing
  a wake -- nothing else is going to pump an event loop that may not even be
  running, and there is no cross-thread race to guard against since this IS
  that thread. This is what lets an inline/synchronous producer (and a
  synchronous unit test) observe its own post take effect without a real
  Textual app running.
- **The `bool` wake-success contract.** `inbox.post()` returns `True` unless
  a *needed* wake failed to deliver -- checking `post_message`'s own return
  value (`False` on an already-closing/closed pump), not just whether it
  raised. The value itself is never lost either way -- it stays in the
  inbox for whatever next drains it -- but a caller with its own
  diagnosability contract for "this update must become visible" (the
  setup-reload worker's `#5220` fix) can use a `False` return to fall back
  to a direct, off-thread diagnostic write, mirroring the one
  narrowly-scoped, already-documented exception for a producer with no app
  to post into at all. A caller that takes its own fallback this way must
  also `inbox.discard(slot)` the posted value first -- otherwise a later,
  unrelated drain would still pick it up and re-apply it against state the
  fallback has since torn down.
- **`background.run_background(...)`** wraps the common "spawn a worker
  thread, post its outcome into the Inbox" shape (busy label, quiet mode,
  cancellation via `_bg_cancel`, thread tracking via `_bg_threads`) so
  `_run_bg` and similar call sites don't hand-roll it themselves.

**Static enforcement.** `tools/check-picker-inbox-discipline.py` (AST-based,
modeled on `tools/check-headless-launch.py`) scans every `picker_tui/*.py`
file (except `inbox.py` itself, which IS the primitive) for a raw
`call_from_thread(` call and fails the build if one is found, with an inline
`# inbox-guard: allow <why>` escape hatch for a genuinely-intentional
exception. It runs in CI alongside
`check-headless-launch.py`.

**Known remaining gap.** `engine_pivot_actions.py`'s
`_run_task_action_progress()` still mutates a shared `prog` dict's keys
(`pct`, `msg`, `done`, `error`) directly from its worker thread and relies on
polling + GIL safety rather than routing through the `Inbox` -- a real, if
lower-priority, violation of this invariant that predates `Inbox` and has
not yet been migrated. Threading it through `Inbox` safely (without
regressing the live progress-bar UI) is a tracked follow-up
(`ThomasMichon/copilot-extensions#5343`), not something the static guard
currently catches (it flags raw `call_from_thread`, not unmarshalled
shared-state mutation).

## Session Lifecycle

The diagram below is the interactive Manager/CLI launch path. Hosted ACP uses
Bridge and Session Host instead of a terminal pane. A session activation,
the worktree's current head and the checkout's Git status are separate facts.
See [startup records and boundaries](../../../docs/agent-lifecycle/startup-boundaries.md)
for the two paths and [worktree lifecycle](worktree-lifecycle.md#the-lifecycle-at-a-glance)
for source landing, finalization and cleanup.

The Python launch entry in `manager_launch_cli` bounds project, configuration
and launch-plan resolution with a watchdog. This includes direct non-mux
fallback resolution and refresh retries. After a local or interactive SSH
child is created, the timer is disarmed before waiting for that child; the
resolution budget is not a session-lifetime limit. Every return or exception
also cancels the timer. `agent_worktrees.__main__.cmd_launch` remains the
compatibility entry for callers.

```
{project}                         # launch binstub
  |
  v
launch-session.{ps1,sh}           # Worktree Manager launcher: pre-flight
                                   # update, venv activation (agent-worktrees'
                                   # own cmd_launch resolves this install
                                   # live, or falls back to a direct, non-mux
                                   # launch when Worktree Manager is absent)
  |
  v
agent-worktrees resolve           # picker UI, worktree creation
  |                                 emits JSON launch plan, exits
  v
Setup script runs                  # tools/setup/setup.{ps1,sh} or config-driven
  |
  v
Copilot CLI session                # your work happens here
  |
  v
Post-exit checks                   # detect completion markers
  |
  +-- status: pushed  --> finalize (validate content on default branch, cleanup)
  +-- status: active  --> preserve worktree for later resume
```

A config-declared normalized `setup_hook` receives one guarded writer root in
`AGENT_WORKTREES_CONFIG_ROOT`. The launcher resolves the default to the
per-project machine-local config directory and validates any explicit
destination before invoking the hook. This is an enforceable cooperative
boundary, not universal filesystem interception: custom launch commands and
legacy setup scripts remain responsible for entering through
`agent-worktrees config-root` before writing concrete setup configuration.

### Actor-free recovery journal

`launch_recovery_store.WorktreeRecoveryStore` adapts the standalone Driver
core's complete recovery-record contract to the existing tracking writer.
It is a bookkeeping provider, not an installed recovery controller or native
admission path. No production launch caller invokes it yet.

Construction takes a canonical, registered worktree-record path, not a path
derived from a recovery descriptor. The descriptor's `owner_ref` must be that
record's qualified execution-machine/project/worktree claim reference;
`worktree_ref` is its worktree ID. The journal additionally binds the immutable
worktree creation nonce. All eleven descriptor fields are exact keys. Source,
lease and native-incarnation references are historical assertions, not proof
of current authority or whole-scope settlement.

The version-1 `launch_recovery_compare_and_swap` tracking-write verb uses the
same registered implementation in the resident and pre-send direct fallback.
Its receiver rechecks the canonical record and receiving execution-space
authority under the strict record lock. An older resident does not advertise
this verb; the existing pre-send fallback uses the current implementation.
After possible admission, a failed acknowledgement stays ambiguous: reread
the same original operation, never select another writer or replay an effect.

One `launch-recovery.json` in the worktree's external launch-state directory
retains complete versioned core records. Revision zero reserves absence;
each CAS appends exactly one phase, preserves the prior step prefix and holds,
and forbids operation-ID reuse across descriptors in that worktree store.
The commit flushes the temporary file, publishes through the existing
write-through/namespace durability helper, then acknowledges. Unknown effects
remain in the complete history after restored observation. Read-only status
does not create directories or lock files, renew authority or clear holds.
Unsupported/corrupt state and the 64-record/2-MiB store limit refuse without
repair, eviction or truncation. No reset or deletion API is supplied.

Actor-free and contained fresh-process CAS controls cover this persistence
contract. They do not qualify native retirement, restoration, automatic
recovery, source-lease enforcement or live rollout. Those remain separate
original-owner/provider integration gates.

`launch_recovery_admission.RecoveryAdmissionInspector` adds passive inspection
over that store and the actual original launch-execution journal. Its caller
supplies an independently retained `RecoveryBinding`: exact descriptor, launch
correlation/operation, approved source-selection references, original
`OwnerIntent` snapshot and opaque native owner handle. The snapshot is captured
at the original launch, not recaptured when an inspector is constructed or
reopened. Construction and inspection compare it with canonical owner state;
closed owners, including `orphaned`, and opaque/unsupported provider bindings
are refused. Provider snapshots are immutable serialized values, not mutable
dataclass references. Inspection matches all request/current binding fields,
requires the exact durable intent/revision, and rereads owner/journal/store
state after checking the supplied lease's conservative remaining lifetime.
The binding also captures the retained provider's optional, opaque `native_scope`
token at its original construction, not when an inspector is reopened.
Supported providers expose this token and `scope_settled(original_token)` as
passive same-object readers. Changed tokens refuse without value/PID matching.
Restoration candidates additionally need the recorded newer authority revision,
an owner-supplied settlement observation and an exact `True` from that original
provider for its retained token. The observation alone is insufficient; missing,
older, failed or unconfirmed provider support remains unknown. Ordinary passive
intent inspection remains available with an older provider.
Opaque lease IDs are not authority
revisions. Changed, missing, revoked or ambiguous inputs remain held, unknown
or marked for same-operation reconciliation; prior holds and unknown work
are not cleared.

The inspector invokes only the retained lease's local `remaining_seconds()`
reader and the provider's passive identity/status readers. It never waits for
or requests cleanup, acquires a grant, installs credentials, writes intent,
dispatches a native operation or reconstructs a lost custody handle.
`candidate` means supplied owned inputs match, not that a real source/controller
was verified or post-owner-loss custody was reacquired. A positive same-owner
cleanup status does not qualify native recovery. Every result keeps
`effects_wired: false`, `native_recovery: unqualified` and `replay: never`.
Neither a result nor a reconstructed inspector is an admission certificate.
No ordinary caller, observer, CLI or RPC is wired to it. Actual current-source
verification, final-boundary serialization, durable provider reacquisition and
native recovery qualification remain unimplemented.

### Original-owner execution decision journal

`launch_execution_permit.WorktreeExecutionPermit` records already-authorized,
action-specific decisions from the original lifecycle owner. It does not issue
permission or authenticate private approval evidence. The owner retains actual
approvals and limits privately and supplies their bounded decision references
independently of incoming recovery requests, credentials and launch receipts.
No ordinary caller or native operation is wired to this source-only adapter.

An immutable `ExecutionBinding` retains the original launch correlation and
operation, worktree `OwnerIntent`, source/account/recipient/route/controller
selection and historical conversation/environment/boot/scope/incarnation
references. These references are bookkeeping inputs, not a complete historical
publisher or live native identity. The guarded writer rechecks current owner
intent, receiving execution-space authority and the original launch journal
under the existing worktree-record lock. It performs no network or callbacks
while holding that lock.

The separate `worktree-launch-execution-decisions` version-1 document,
`launch-execution-decisions.json`, uses the recovery store's same bounded,
indirect-path-refusing, atomic durable publication primitive. Each permit begins
with its owned start decision. Every authorization change, including revocation,
appends a distinct owner decision reference and advances the revision once.
Start approval does not authorize retirement or restoration. One original launch
operation has one permit identity; reopening cannot replace that identity,
rewrite history or reset ordering. Limits are 64 permits, 64 decisions each and
2 MiB overall; full or invalid stores refuse without eviction or repair.

The additive `launch_execution_decision_append` tracking-write verb is version 1.
The actual running resident advertises support through its existing verb/version
discovery. An unaware resident never receives new syntax: the documented
pre-send path uses the same canonical owner implementation in the caller.
No package-version equality or new service is required. After a possibly
admitted write, lost acknowledgements remain ambiguous; reread the same permit
and exact decision instead of issuing a replacement. A matching committed
decision returns without another dispatch. Newer/invalid document contracts
refuse without rewriting. Existing recovery v1 records and their
`lease_revision`/`authority_revision` meanings remain unchanged.

Passive `inspect` compares the exact current permit revision with an
independently supplied owned decision, action, expiry and current approved
source selection. A restoration candidate requires its own newer decision,
not the initial start permission or a larger counter alone. Revocation,
expiration, source changes, stale revisions and missing evidence never become
candidates. A candidate only means supplied owner inputs match; it does not
verify their private approvals, source lifetime, native binding or actual
execution permission. Every result retains `effects_wired: false`,
`native_recovery: unqualified`, `intent_contract: unavailable` and `replay: never`.
The separate Core `PermitRecoveryIntent` data contract and the durable adapter
below do not qualify this inspector or final action admission. Actual source
verification and native scope reacquisition/settlement remain unimplemented.
The journal cannot clear unknown work or legacy holds in the independent
recovery store.

### Permit-aware recovery intent data

`launch_permit_recovery_intent.WorktreePermitRecoveryIntents` retains the separate
strict `copilot-driver.headed-permit-recovery-intent` version-1 contract. Its
constructor takes an independently retained `ExecutionBinding`. Under the same
guarded owner-record lock, the writer checks the exact original launch,
descriptor, recovery operation, current v1 phase/revision and permit identity.
The referenced original permit decision must be an approved start, and the
exact latest permit revision must carry the referenced approved retire or
restore decision. These are stored-data checks, not authentication of approvals,
expiry/current-source verification, native admission or scope settlement.

The separate `launch-permit-recovery-intents.json` binds the worktree creation
nonce and retains the complete execution binding with each encoded intent.
Each operation appends at most its retire intent and then its resume intent,
without replacing the descriptor, operation, permit or original permit revision.
Only revisions within that permit are ordered. Source-lease references,
receiver identity/revision and v1 lease/authority revisions retain their distinct
meanings. The v1 recovery/decision documents are never rewritten, converted or
resealed; v1 unknown work and holds remain authoritative and unchanged. A
preexisting v1 resume cannot be retrofitted without its original permit-aware
retire intent. Construction and reads create nothing.

The additive version-1 `launch_permit_recovery_intent_record` writer advertises
through the running resident's existing verb/version roster and optional
`tracking_write_recovery_intent_contract` declaration. That declaration is
`durable-intent-only`, with native recovery unqualified and effects unwired.
An older resident lacks this optional capability, not all prior operations;
the existing pre-send path selects the same current local writer. There is no
new service, package-equality gate or effectful probe/replay. Existing callers
can ignore the additive declaration. Core data-only support alone does not
establish that this owner adapter is available.

The bounded journal uses the existing atomic durable publisher, strict
canonical-path/nonce checks, 64-entry and 2-MiB limits. Corrupt, future, full,
conflicting or indirect state refuses without repair, eviction or overwrite.
After a possibly admitted request, reread the same operation: an exactly matching
saved phase returns without another dispatch, even if later decisions or phases
have advanced. Acknowledgement loss does not select another writer or replay an
effect. Actor-free and contained process/transport controls cover this source
boundary only. No ordinary caller, passive admission consumer, native effect,
credential acquisition, observer or rollout is enabled by it.

### Launch-owned pane assets and current boundary handlers

Windows Picker and `sessions.mux_new_session` creators coordinate through
`~/.psmux/launch-locks/<sha256-session-name>.lock`. The kernel lease uses the
shared singleton library's sparse lock byte; it is not the seed-admission lock.
Both paths recheck after acquisition and while contended. Discovery releases
the lease even when the native creation client has not returned yet; neither
pane argument receipts, attach nor the backend lifetime retain it. Different
session names use different leases. Query failure/timeout refuses creation.
Lock files remain in place; process death releases kernel ownership without
PID-based stale-lock deletion. A failed discovery query or nonzero client exit
after dispatch leaves the engine's pane argument handoffs intact as uncertain;
it is not proof that no pane exists. If Picker's client fails after publication,
it preserves argument, receipt and token handoffs and offers no automatic
retry. Its failure result requires inspecting the existing session first.

A late detached join reports `created: false` without creating pane arguments
or claiming/typing a seed. Typed Bridge acquisition still refuses a live mux,
and exact-restart receipts never credit another creator's session as their own.
The Picker cleans only its unused handoff before following its existing join
path and cold-seed refusal. This Windows primitive does not replace the
engine's broader tracked-worktree lifecycle fence, the separate `pane_create`
new-session fallback or POSIX parity;
older installed creators do not participate in this gate.

For a tracked worktree, a constructed Manager launch and the engine's
new-session/new-window builders copy the selected canonical pane assets before
creating the pane. The authoritative `record_path` comes from the launch plan.
`session_shell.prepare` places each execution's copy under that record's
existing `launch-attempts` state, outside both declared installation roots.
The executing engine advertises `pane_shell_version: 1`; Manager migration
requires that capability, and direct pane builders check the selected wrapper's
version-1 control marker before adding its new arguments. Older peers keep
their existing construction without receiving unsupported control syntax.
Windows copies its one-shot file launcher too; child argv and native interactive
prompt receipts retain their existing transport. Creating these assets does
not admit a launch, claim a seed or prove that Copilot started.

For prepared Windows panes, both builders place the one-shot argv manifest and
its optional consumption receipt in the copied shell's `pane-args` directory,
not either removable runtime. The launcher consumes and deletes the manifest
before invoking the wrapper. Rejected-launch cleanup is scoped to the matching
launcher. Producers expire only their own directory; the machine-wide monitor
uses the existing registered-project inventory and explicit tracking roots to
find every registered project's UUID-scoped shell directories, without changing
or relying on an ambient active project. An unavailable project does not prevent
expiry in other projects; inventory failure still permits legacy expiry.
Expiry removes only
unconsumed manifests older than 24 hours, never the copied scripts or their
execution state. Legacy peers retain their runtime-local transport and expiry.

The copied shell passes bounded start/end requests to the then-current completed
Manager generation in the originally selected root. It captures native mux
session and pane identity before executing the child. The Manager's synchronous
`pane_lifecycle` owner requires `--contract-version 1` before effects and records
into the existing mapping registry without
provisioning a runtime or starting a service. An end request must match the
original installation/source-selection identity and a registered live CLI pane;
it retires only that pane. Concurrent handoff panes keep their own live mapping
until exit, so an unsuccessful successor does not erase its predecessor.
Identity fences also apply to tombstones; duplicate observed exits are read-only,
and registry loss or corruption never acknowledges an unrecorded exit.
Successful end admission persists `observed_end` with the actual child exit
code, distinct from an unobserved loss. Admitted changes publish a bounded
observation to an existing status monitor without starting one; unavailable
monitor delivery is reported separately from durable registry admission.
Logical-owner checks resolve worktree path aliases using native real-path and
case semantics; snapshot-CAS fences still compare the exact stored bytes.
Same-owner reconnect preserves native-discovery identity and the latest observed exit, and companions select
their pinned pane rather than assuming a single CLI entry. Dead CLI entries
remain fenced across reconnects; delayed creation and CAS retries cannot revive
them or a same-incarnation tombstone. A pane exit cannot revive an explicitly
retired whole mapping. On end, both copied
shells provide runtime and launch correlation for a bounded `pane_exited` write
through the current installed engine command, never captured argv or PATH.
This optional diagnostic cannot change registry admission or Copilot's exit,
and an uncertain write is not replayed by a duplicate end.
A start replacing another incarnation's tombstone must obtain fresh native
CLI/pane/path proof through the same discovery owner as creation registration.
It rechecks that proof after snapshot-CAS contention rather than treating a
different incarnation or later timestamp as authority to erase recorded exit.
Creation registration always confirms the current native CLI pane, incarnation,
live state and worktree path. The version-1 boundary's fenced `cancel` retires
its pane if transport validation or provisional receipt publication fails
before child dispatch, without claiming an observed child exit. Start remains
before the provisional receipt so its grace interval cannot mistake a pending
start callback for child readiness. Windows command-invocation failure reports
a nonzero result rather than retaining a stale successful native exit code.
Missing/incompatible handlers and
unconfirmed responses close quietly without claiming notification delivery.

These are shell-storage and callback boundaries, not complete installation
survival: unsupported seed/setup paths can still retain runtime-Python waiters.
Untracked/anchor, older-owner and MSYS/Cygwin launcher paths retain legacy construction. Copied assets
are retained in launch-owned state; no age-based sweep may delete a live or
unconfirmed execution. Remaining launch/admission and reclamation integration is
tracked by [installation-independent-sessions](../../../efforts/active/installation-independent-sessions/README.md).

`launch_seed_exec._prepare` separates finite policy, literal argv/environment
preparation and seed claim from the unchanged legacy spawn/wait path.
The internal `launch_seed_native` backend provider reuses that preparation and
the existing prompt-free execution receipts. Its finite callbacks reconstruct
the original record incarnation, correlation, phase and claimed seed; a native
owner must retain its actual child handle across the PID/birth observation.
Only definite spawn failure restores a claim. Actual spawn finishes it, while
terminal or unknown outcomes never authorize automatic replay. Return records
the actual child code separately from uncertain bookkeeping.

Seed preparation and invocation refusals also append a best-effort
`launch_seed_failed` activity event with a fixed reason code, known exit code,
available attempt/operation correlation and exception type or OS error numbers.
Prompt text, argv, environment values and exception messages are not retained
in these diagnostics. This survives a closing pane without changing the
execution-receipt schema or granting retry authority. A headed-core preparation
error after a seed claim records `unknown` on the original execution and leaves
the handoff retained; it never restores or resubmits that prompt.
Failed callbacks retain validated caller-supplied correlation even when no
execution can be reconstructed; invalid operation identities are omitted.

The provider also advertises `backend_process_receipts` with `direct-v1` and
`headed-native-child-v1`. The additive headed spawn callback accepts
`--headed-state-file` and `--headed-session-id`, with the original private
nonce inherited through `AGENT_BRIDGE_SESSION_HOST_NONCE`, never a token on
the command line. The caller still supplies its retained coordinator PID/birth.
The core resolves the distinct live native PID/birth from a bounded,
duplicate-refusing state read only when the nonce, session, mode, receipt
capability and both process identities match. Unknown, exited or replaced
processes cannot finish the seed. Old direct callbacks and the version-1 JSON
and NUL preparation replies retain their meaning.

The separately advertised `backend_preparation_modes` adds
`headed-live-owner-v1`. Full JSON backend preparation accepts
`--backend-mode headed-live-owner-v1`; setup, NUL preparation replies and
callbacks reject it before effects. Eligible local interactive native commands retain
the selected core executable under the original operation and return a typed
headed descriptor with the original native argv, session, state path and cwd.
An unambiguous fresh launch selects one native session ID before creation;
explicit resume preserves its ID. ACP, AHP/remote-connect, ambiguous selectors,
subcommands and custom launchers stay direct. No effectful new-syntax probe or
fallback replay is used.

The Python invocation boundary selects the retained core for a direct
`copilot` executable with one explicit `--session-id` or valued `--resume`.
Its original execution attempt retains seed custody and performs a live
pre-native admission check, including incarnation, pending intent and cold
worktree checks. The native callback, not coordinator creation, records the
backend PID and finishes the seed. Receipt uncertainty keeps the handoff and
actual wait; it does not restore or replay. Custom/intermediary commands,
ACP and unselected sessions retain their existing Python execution paths.
Full caller convergence is still in progress.

Recordless normalized setup (including anchor launches) invokes the same
retained headed core at its final backend handoff, after environment priming
and setup hooks. The setup script calls its selected Worktrees runtime's
internal `normalized_backend` entrypoint only for a direct `copilot` executable;
custom providers and `gh copilot` retain their existing shell invocation.
The entrypoint uses the same native argument selection as recorded launches,
preserving explicit resume, preferences and literal input. Unselected ACP,
AHP, help and ambiguous/remote modes keep their original native invocation.
An eligible fresh launch selects one identity; repository hosting policy is
checked before core preparation and again through live-owner startup admission.
Native directory overrides must match the caller's selected execution directory;
an allowed caller cannot admit a different target through `-C`.
The core receives directory-bound argv even on resume without an explicit `-C`,
so historical session metadata cannot restore a different workspace.
A fresh `copilot-launch-<operation>/` directory under the OS temporary root
retains the copied runtime and native receipt without inventing a worktree
record or using the anchor claim ledger as launch authority. This path adds no
recovery or auth admission. Executable staging uses the existing private-directory
primitives, independent of umask, and checks its temporary parent against
cross-user replacement (a normal sticky shared temporary root is supported).
The installation's storage and `launch-attempts` directory are not used for
these executable assets. Their existing permission modes and ancestors do not
gate resume and are not changed. Unusable or replaceable execution staging
still reports a preparation failure before core execution.
A missing/incompatible selected runtime or uncertain native receipt never
replays the original command through a raw-backend fallback. Legacy direct
script use with no Worktrees runtime selection retains its existing behavior;
an explicitly selected installation with no usable resolver/runtime refuses.
Resolver calls temporarily bind the explicit launch installation and restore
the prior ambient runtime root before setup/backend execution.

The selected POSIX provider separately advertises `posix-headed-env-v1` in
`backend_execution_modes`. A copied seeded setup discovers it before
preparation and may supply `--backend-mode headed-live-owner-v1` to its
long-lived `exec` owner. The unchanged NUL preparation format still carries
only the original backend argv and execution hint. That original owner
uses the retained core caller, rechecks admission immediately before native
creation and records Copilot's distinct PID/birth, not the coordinator's.
Its actual exit remains independent of receipt certainty. An uncertain
receipt retains the seed handoff and reports an unconfirmed outcome without
replay. Unsupported commands and older providers retain direct exec.
This does not qualify native POSIX terminal/SDK behavior on a Windows host.

Admission-only/no-seed setup additionally requires the selected provider's
`setup_admission_modes: ["posix-live-owner-v1"]`. The planner checks it before
copying assets; the copied shell checks again before setup or backend preparation.
Both preparation phases carry `--admission-only`, plus any preserved seed or
native-resume selection, and cannot claim a seed. The exec phase retains those
constraints through a final intent, incarnation, liveness and cold-worktree check.
For eligible headed commands, the original owner holds the creation lease across
the retained core wait, including its pre-native callback. For direct/custom
backends, it acquires the lease after inherited-descriptor scrubbing and holds it
through kernel exec; the non-inheritable descriptor closes only on successful exec
or unwind. A late seed or changed resume selection refuses creation, not a retry
that claims the new intent. Providers without this capability retain the legacy
admission owner before effects; custom backend syntax does not bypass the fence.

The provider's read-only `--describe-contract` reports
`agent-worktrees.native-seed` version 1 and its supported preparation output
formats from the executing runtime. JSON remains the default, with unchanged
fields and effects. The additive `--output-format nul` is available only for
`prepare` and `setup`; callback phases reject it before runtime selection or
receipt mutation. Copied canonical POSIX setup conditionally consumes this form
after discovering support from the selected current runtime. Unsupported or
unknown providers retain the legacy launch plan; a changed/incompatible runtime
at copied setup entry refuses before admission rather than replaying effects.
Existing JSON callers need no capability probe or migration.
The optional preparation-only `--environment-reply execution-hint` returns only
the new execution hint, advertised separately in `preparation_environment_modes`.
Copied POSIX setup requires it before using the option: unused inherited values,
including non-UTF-8 POSIX environment bytes, never enter its NUL preparation
reply. The shell still inherits those bytes unchanged. The default `full` mode
and existing JSON/NUL callers retain their complete reply semantics.
Both preparation forms reject an empty executable before any seed claim or
process query; the NUL encoder and reader retain the same nonempty-executable
rule. Empty subsequent arguments remain supported.

For `setup` only, an omitted `--process-start-time` asks that same preparation
owner to obtain the supplied PID's birth token through `locks.process_start_time`.
The token is verified before effects and again after preparation, before
recording the existing setup owner. Missing/unreadable birth, an invalid PID,
or an explicitly empty/mismatched token refuses; a changed incarnation after
preparation records `unknown`, not a confirmed spawn or automatic replay.
The read-only descriptor advertises this additive behavior in
`setup_process_start_time_sources: ["caller", "provider"]`. Existing callers
continue supplying their token unchanged, and the JSON/NUL preparation replies
are unchanged. Copied POSIX setup establishes this capability on its selected
runtime before omitting the token and never retries an uncertain preparation.
Backend
`spawned` callbacks still require the native child's captured birth token;
this setup-only query is neither a retained child handle nor backend
exec/terminal/signal qualification. No Bash-specific process ABI, separate
identity command, subprocess preflight or lifetime helper is introduced.

The POSIX `exec` phase is a separate, optional backend execution mode,
advertised in `backend_execution_modes` as `posix-exec-v1` and the additive
`posix-exec-env-v1` by that same selected POSIX runtime (the Windows list is
empty). It takes the original prepared
correlation/operation, literal backend command and an empty
`.native-seed-exec.*` status file in the launch-owned
`.shell` directory. It does not prepare or claim a second prompt. The helper
exec-replaces the native shell's foreground child, preserving its PID, canonical
birth, streams and process group; Python never waits for the backend's lifetime.
A double-forked observer uses a close-on-exec error pipe, following the POSIX
subprocess spawn convention, then calls the existing spawn or definite-failure
owner. The intermediary is reaped before exec, so the backend inherits no
observer child or zombie. The observer remains in caller containment, ignores
only terminal interrupt/quit, and is bounded to ten seconds plus a one-second
hard termination grace. It writes only `0` or `3`, never prompt/argv/environment
bytes, to the private completion file.
Immediately before exec, the child closes unrelated descriptors discovered
through the native descriptor directory, retaining only stdio and its
close-on-exec observer writer. This matches the legacy `Popen(close_fds=True)`
backend boundary, including inherited descriptors above a subsequently lowered
file-descriptor limit. The environment pipe has already been consumed and
closed; the finite observer keeps its own protocol and runtime custody.

`posix-exec-env-v1` additionally accepts an inherited
`--backend-environment-fd` greater than 2. Copied setup requires this capability:
it preserves its inherited environment, applies only the new backend execution hint
from the preparation reply, and never puts environment values in external argv.
The exec interpreter starts with Python overrides removed. A finite, private
NUL pipe carries the original export-presence/value pairs for `PYTHONPATH`,
`PYTHONHOME`, `VIRTUAL_ENV` and `__PYVENV_LAUNCHER__`, including empty or unset
values. The last variable can be consumed by macOS Python before application
code runs. The provider reads a versioned frame with a ten-second/16-MiB bound,
closes the descriptor before observer creation, and restores those four entries
only in the environment passed to the actual backend exec. It does not evaluate
shell text, import the finite provider's sanitized environment, or add a resident
environment helper. Existing exec callers without the descriptor are unchanged;
other phases reject it before runtime selection or receipt effects.

The exec pipe is not backend readiness or application acknowledgement. A fast
exit before the live PID/birth check, observer loss, or incomplete observation
retains an unknown handoff rather than restoring a successfully executed
prompt. Catchable interruption or encoding failure emits an unknown marker before
closing the pipe, not success-shaped EOF. As with the POSIX subprocess
error-pipe convention, uncatchable death at the exec boundary cannot be
distinguished from exec followed immediately by death; PID/birth is identity
evidence, not a separate kernel exec attestation.
Before exec, the helper restores `SIGPIPE` and the available `SIGXFZ` /
`SIGXFSZ` dispositions to default, matching the prior subprocess boundary.
If exec unwinds, it restores the helper's original handlers before reporting
failure or uncertainty; CPython's ignored dispositions do not reach a
non-Python backend.
During the exec attempt, caught `SIGINT` immediately enters interrupted cleanup
and refuses exec, including an interrupt inside Python's PATH search. Only
cleanup-time interrupts are deferred until the non-success marker is published,
the pipe is closed and the helper's handlers are restored. Successful exec
resets the caught handler in the kernel. An already ignored `SIGINT` remains
ignored. Cleanup-time interruption cannot turn a failed exec into success-shaped
EOF.
Only the explicit exec-error path permits restoration. The copied
`native-seed-setup.sh` consumer discovers this capability before invoking the
phase. Bash retains the actual foreground wait, original stdin/terminal and
exit code; the backend's direct child exec-replaces Python instead of retaining
a Python lifetime waiter. Bash catches its own terminal interrupt while the
backend receives and handles the original signal. After the child returns,
Bash settles the bounded status-only observer receipt and resolves the return
handler afresh. Every unconfirmed observer result, including status 3, warns
without changing the actual backend exit code; an already settled status 3
does not trigger a second mutation. Exec never runs through the finite provider timeout.
Return callbacks first discover the then-current version-1 handler read-only.
Missing or incompatible handlers close quietly without claiming receipt
delivery. A compatible callback failure warns unless a fresh read-only probe
confirms removal or incompatibility; a timeout, producer or validator error
remains indeterminate and warns. An existing but non-executable interpreter
also remains indeterminate, rather than being classified as absent.
No effectful callback is replayed.
Ordinary provider syntax/default replies and Windows child-handle ownership
are unchanged. Real Copilot/mux and supported installation-removal acceptance
remain separate from the copied native consumer controls.

The planner queries the descriptor through the exact current completed
runtime's retention bootstrap before selecting native setup. The copied
consumer checks again at entry and before backend preparation, without a
capability cache. Each query, its preparation and its exec use the same selected
interpreter array; a selector change cannot substitute another provider between
discovery and seed effects. Descriptor output streams directly into a separately
bounded validator using that interpreter's stdlib, with a 64-KiB input cap and
ten-second deadline. Both producer and validator must succeed; an escaped
stdout holder cannot extend collection indefinitely. Control utilities use the
shell's standard utility search to resolve an absolute executable independently
of the backend's unchanged PATH, without applying that search PATH to the child.
Lookup removes a matching inherited shell function only in its subshell and
uses `getconf PATH`; stock macOS Bash's `command -p -v` does not reliably locate
utilities under a restricted caller PATH.
Validation uses neither shell evaluation nor a second identity RPC. Effect-side current-runtime
validation remains authoritative across a selector race. Admission-only launches,
including native resume, migrate only when the separate live-owner capability
above is available; finite setup alone is not equivalent exclusion through startup.
Copy-only relocation
does not query capabilities or add admission flags: cold `embody` retains its
existing prompt owner. Custom setup and unsupported runtimes keep their
legacy path; no effectful invocation is retried in another mode.
After setup admission, the copied shell clears an inherited backend execution
hint. The actual backend receives only its own new hint. POSIX
`env_script` launches and a nonempty effective `BASH_ENV` retain the legacy owner before capability discovery or
asset copying: arbitrary sourced early exits and replacement EXIT traps cannot
share the native setup's sole EXIT callback without changing shell semantics.
The planner uses the selected session/profile environment over inherited
values, including an explicit empty override. Direct/stale native setup also
refuses a pre-existing EXIT trap before admission instead of replacing it.
Mux plans require an explicit `BASH_ENV` override before selecting this owner:
the server/session environment can differ from the planning client. An empty
override permits native selection through both Manager's corrected literal
forwarding and the Python pane builder; a nonempty or unknown initializer
retains legacy ownership. Direct/no-mux plans use their actual inherited and
selected environment. There is no separate renderer-admission flag or
renderer-capability handshake, and these rules do not depend on marketplace
cells. Full Manager launch and installation-survival acceptance remain open.
An explicit empty initializer is applied by an absolute POSIX `env`, resolved
through the standard utility path without changing the backend's `PATH`, before Bash starts,
including when an older environment renderer passes literal quotation marks.
This preserves inherited Python-sensitive variables without initializing a
Python interpreter. Manager refreshes only the legacy Python seed envelope,
not native shell hosts or their `env` prefix. Manager versions that overwrite
every seeded command's executable must receive that launcher correction;
there is no renderer-capability handshake or conservative planner fence.
JSON resume plans use direct/no-mux eligibility as their emitted plan specifies.
Plans containing non-UTF-8 POSIX command or record-path bytes also retain that
owner before discovery or copying; the literal reply remains strict UTF-8.
Direct NUL preparation with such arguments refuses before runtime selection or
seed claim rather than admitting an unencodable handoff.
The existing outer owner records the actual final setup status. A stale/direct
native envelope with an environment script refuses before admission or sourcing.
This unsupported path remains an installation-survival gap, not native closure.

The NUL reply is one fully encoded UTF-8 byte sequence, with a NUL after every
field, in this order:

1. `agent-worktrees.native-seed-reply.v1`.
2. Attempt, resolution and operation IDs, then parent ID and setup seed ID;
   each absent optional ID is an empty field.
3. Decimal environment-entry count, or `-1` for inherited environment. Zero
   means an explicitly empty replacement environment. Each entry contributes
   its literal name followed by its literal value, not shell assignment syntax.
4. Positive decimal argument count, followed by that many literal arguments.
5. `complete`, then EOF.

Empty fields, quotes, metacharacters, Unicode and embedded/trailing newlines
remain literal. Unrepresentable NUL/UTF-8 values are refused without partial
output; a seed already claimed during preparation remains held and the
execution becomes unknown, never automatically restored or replayed. A reader
must validate the complete frame and successful finite producer exit before
dispatch. It must not pass reply fields through command substitution (which drops NULs), `eval`,
word splitting, or source the fields as shell code. The provider does not
spawn a backend or retain a parser to wait for one; prompt-bearing reply bytes
remain on the private preparation pipe, outside execution receipts and logs.

`scripts/native-seed-reply.sh` is the Bash reader for this frame.
Dot-sourcing it only defines functions. `aw_native_seed_read_reply` consumes
stdin through EOF, clears previous output, validates framing and correlation,
and then publishes literal `AW_NATIVE_SEED_ARGV` / `AW_NATIVE_SEED_ENV` arrays
and the correlation fields. It neither exports environment entries nor executes
arguments; an environment count of `-1` stays distinct from empty replacement.
Invalid or truncated input returns 3 with a prompt-free diagnostic and no
partially published reply. Counts use canonical decimal with at most nine
digits, never provider text evaluated as arithmetic.
The final read must report EOF specifically; an interrupted or otherwise failed
empty read is not proof of stream completion. Bash also returns status 1 for
nonblocking-pipe and bad-descriptor errors. One finite Bash subshell probes EOF,
requiring status 1, no trailing bytes and no read diagnostics. Only diagnostics
pass through command substitution; reply fields stay in the original shell.
This adds no external executable or resident helper.
Closed stdin is refused before that subshell can reuse descriptor 0 for its
capture pipe. Internal parser diagnostics are suppressed; every input refusal
uses the same generic diagnostic.
Parsing uses ASCII collation and case-sensitive matching independently of
caller settings, restoring the caller's locale and `nocasematch` option on
success and refusal.
The reader suppresses caller xtrace while private fields are in use and restores
the original tracing setting afterward; it never traces reply data itself.
The existing installers, publication inventory and uninstall profile own this
asset; `session_shell.prepare` can copy it with the POSIX normalized setup,
launch-command and reconciliation scripts outside the removable roots.
The copied `scripts/native-seed-boundary.sh` adds a finite transport.
`aw_native_seed_phase <root> <provider-arguments...>` reselects that root's
current completed numbered runtime on every call, invoking its retention
bootstrap and version-1 backend provider with closed stdin. It neither searches
PATH for an engine nor falls through to another installation. An absent,
incomplete or incompatible provider returns 3. Python-specific environment
overrides are removed only in the finite child.
The copied shell owns a separate provider job group, one ten-second deadline and
group cleanup; its 50-millisecond sleep children exist only during the call.
It streams stdout without prompt-bearing temporary files. Nonzero provider
exit, timeout or inherited-group descendants retaining the pipe are unconfirmed, not successful
preparation. `aw_native_seed_prepare` takes the same arguments and consumes the
NUL frame with the sibling reader. Bash 3.2 cannot wait for process substitutions,
so the finite supervisor appends a per-call completion field only after its
actual provider wait and group cleanup succeed. The reader's optional expected
completion field must match before EOF; ordinary reader calls still require
the unchanged provider frame followed immediately by EOF. The completion value
stays out of provider arguments/environment, including with caller `allexport`.
Missing, mismatched or trailing completion data clears all reply fields,
including a complete frame followed by a failed producer. Every field and EOF
read shares the original deadline; a late EOF cannot authorize dispatch.
At invocation, `mktemp` creates a private status-only file beside the copied
helper in the existing launch-owned directory. The supervisor writes only
`0` or `3` after its provider wait/group cleanup; the collector waits for that
receipt, not arbitrary stdout EOF, after malformed input. Settlement has at
most one second of additional grace. The call removes that exact control file;
its write uses `>|` only on this invocation-owned file so caller `noclobber`
remains unchanged. Control-path failures use the generic refusal diagnostic.
If the caller is lost, the existing launch-directory owner retains custody.
No reply, argument or environment data is written there. Creating/removing the
receipt adds two short-lived utility invocations; dot-sourcing creates nothing.
As with the existing POSIX process owner, descendants must retain their inherited
group. A deliberate session/group escape is outside that custody contract:
retained stdout still causes bounded, unconfirmed refusal, not late success or
a claim that the escaped process was retired.
The transport does
not apply the reply environment or execute backend arguments.
Caller stdin, descriptors and tracing settings remain owned by the caller.

No production POSIX caller selects that setup path yet. Capability discovery
and upgrade/rollback selection, canonical process-birth capture, backend
custody, foreground terminal/signal behavior and removal of both runtime-Python
waiters remain separate integration gates. This finite transport does not
authorize replay of an uncertain preparation or qualify installation survival.

On Windows, a current engine recognizes its canonical normalized setup's
`native-setup-owner-v1` marker, a PowerShell 7 host and the selected canonical
pane wrapper's `native-console-owner-v1` capability. It copies setup, the
existing command wrapper, native adapter and machine-settings helper into the existing launch-attempt
namespace outside both installation roots, then returns that setup command
directly instead of a deferred Python waiter. Preview plans create no assets.
The normal outer `launch-command.ps1` prefix is retained and relocated with its
sibling setup, preserving that owner's existing same-host dot-source fast path
and its fallback semantics rather than introducing another forwarding layer.
Resolution inserts the same typed attempt/resolution correlation before the
native argument envelope. Old scripts, Windows PowerShell, custom launchers and
POSIX retain their previous path rather than silently accepting new syntax.
An older pane provider also keeps the legacy command. A new prepared Windows
pane receives a copy of the engine-owned native helper beside the canonical
wrapper. Both waiting shell owners suppress only their own Ctrl+C/Break
cancellation while the backend decides whether to continue or exit; this
preserves outer post-child callbacks as well as child survival. Close/logoff
handling and the pane's kill-on-close Job remain intact. Older engines do not
copy this helper, so a newer wrapper without it retains its previous behavior.
The copied setup performs finite admission/preparation before hooks or backend
dispatch. It records its existing host PID/birth as the launcher owner, leaves
the prompt unclaimed, and passes its operation ID as the backend's parent.
Admission-only preparation takes the existing worktree lease only for its
preflight; seeded preparation uses the seed authority's own guards. Neither
holds a seed-admission lease through the child lifetime. This does not yet
qualify the separate concurrent mux check/create/join contract.
Admission-only setup protects its direct backend wait with the same native
console-control helper, including same-host PowerShell-script execution.
The outer pane's handler does not substitute for this setup-host protection.

Cold `embody` uses the same canonical Windows setup selector to copy those four
assets before mux creation for seed-free and terminal-fallback launches, without
adding finite seed/admission flags or claiming a prompt. Qualified startup
prompts retain their existing deferred preparation; already-prepared commands
are left unchanged. Resume arguments and the native argument envelope remain unchanged;
copy-only preparation does not probe Manager because it adds no provider flags.
The existing pane-construction owner still selects and health-checks Manager;
finite native activation retains its separate peer-capability check.
Copy failure refuses before spawn. Existing live-mux joins and previews do not
copy assets. This closes an actual consumer's installed-script dependency, not
the generic uninstaller's conservative rooted-argument refusal or live removal
qualification. Setup-time runtime arguments remain attributable startup data,
not evidence that uninstall admission has accepted a running session.

At the engine's final Windows mux command boundary, copied canonical PowerShell 7
setup commands with the fixed `-NoProfile -NoLogo` host options move their
startup argv into a second one-shot manifest beside their copied command
wrapper. Seed selection and resolution correlation still inspect the typed
command before serialization. The child process command line contains only
the copied wrapper and manifest paths, not setup's runtime-Python/root values.
The wrapper validates the version, its own identity and string argv, deletes
the opened manifest before setup, and preserves pane-appended prompt arguments.
Its same-host setup optimization, native console handling and outer Job owner
are unchanged. When adding a wrapper around direct setup, its own
reconciliation is bypassed so setup retains both normal and recovery policy.
Rejected outer publication/launch removes the matching nested
handoff; abandoned startup handoffs share the existing 24-hour expiry.
Uncopied/custom commands, older copied wrappers and other host options retain
their previous invocation. This transport does not exempt any process from
uninstall consumer checks or establish real installed-removal survival.
Manager's separate Picker/retry producer applies the same copied-reader marker
gate in its shipped PowerShell helper, without starting another Python process.
Every retry gets a fresh startup handoff. Known creation failures, unused
concurrent joins and failed outer receipts clean up that attempt's inner file;
publication uncertainty retains it alongside the outer handoff. Creation
leases, seed correlation and native process custody remain with their existing
owners.

The Windows `scripts/native-seed-boundary.ps1` adapter is dot-sourced
into that existing setup owner. It retains the actual child handle and wait.
An internal, opt-in `BeforeResume` callback can instead request suspended native
creation inside that same owner. `native-seed-process.ps1` loads its sibling C#
helper in-process; it starts no compiler process, launcher or additional waiter.
The helper uses `CreateProcessW` with `CREATE_SUSPENDED` and an explicit inherited
handle list, retaining the actual creation handle and birth before any child code
runs. Only duplicated standard handles and explicitly supplied additional handles
are inherited; unrelated inheritable handles are excluded. The callback receives
that creation handle, PID and `windows:` birth and must return exactly boolean
true before the owner resumes the child. Publication refusal settles only this
unexecuted creation before recording `spawn-failed`; uncertain native resume is
not relabeled as a definite spawn failure. Any resume attempt ends permission
to terminate the child as an unexecuted creation. A zero suspend count retains
the existing wait, actual exit and uncertain terminal receipt without retrying
resume. Unconfirmed termination raises a distinct cleanup error, never the
definite OS-spawn-failure class that permits seed restoration.
An internal caller publishing the originating client can additionally request
`RequireDirectClient`. This requires `BeforeResume` and, before creation or
publication, refuses headed preparations, relative or substituted executable
paths, non-`.exe` commands and missing native-image headers. The prepared target
must be the caller's explicitly selected executable, not a coordinator discovered
later. This is a direct-launch check, not an attestation of an arbitrary native
executable's behavior. A refusal invokes the correlated `spawn-failed` callback
to restore a prepared seed only while no child has been created; restoration
never repeats the original seed or relaxes uncertain-creation handling.
An independently updated caller must check the actual
loaded function's parameter metadata before requesting it; older copied adapters
do not acquire this optional support from a package-version comparison.
The original byte transfers, admission,
head-writer fence, wait and terminal callback remain with the shell.
The canonical build selector and its trusted admission counterpart include the
C# companion; wheel and source-distribution round trips retain all three native
assets, not only the PowerShell loader.
No production caller currently supplies this callback. It is not MCP capability
advertisement, an anonymous owner bootstrap or automatic caller enrollment.
The focused `tests/test_native_seed_process.py` and `tests/test_native_seed_shell.py`
controls exercise actual birth, pre-execution refusal, literal arguments,
environment/cwd/stdin/output/exit preservation, exclusive section inheritance,
final-handle cleanup and the existing admission/wait path. The MCP source packet also runs actual offline native Copilot through this
existing creation/wait owner with direct-client publication, delayed MCP startup,
original byte streams, fixture-provider context parity and natural settlement.
Preparation, admission and execution receipt responses are substituted, and the
MCP provider implements a synthetic protocol rather than the production optional
receiver. The separate physical-receiver/custody packet now independently
exercises publisher exit and this retained wait owner. The latter keeps the
same preparation/admission/execution receipt substitutions, but uses the real
optional receiver and custody handover path, retaining the actual client,
conduit, keeper and upstream across replacement and rollback. It requires the
original wait owner to remain alive through those transitions and exit
naturally with its client. Neither packet qualifies an installed
adapter or production caller selection. Headed creation still belongs to its
separate actual-client owner, not the shell's coordinator handle.
The headed path discovers preparation/receipt support against one captured,
completed immutable runtime slot for preparation, admission and spawn; each
finite call independently refuses a changed current selection before effects.
After actual child exit, terminal observation resolves the then-current provider
so removal of the outgoing slot does not strand its return receipt. It retains
the version-1 contract and original execution correlation/operation identity.
A missing or incompatible current provider leaves that receipt unconfirmed,
preserving the actual exit without retrying preparation, creation or the callback.
Older providers retain direct execution without receiving new syntax.
Before coordinator creation, providers advertising
`backend_preadmission_modes: ["preadmitted-manifest-v1"]` use the fast bounded
pre-admitted path: the shell acquires the O(1) per-worktree launch fence
(`.launch-fences/<worktree>.lock`) and per-session kernel lease
(`.session-locks/<sha256>.lock`) in fixed order (shared with head-changing
record writers), calls `--phase prepare` with explicit `--preadmit-parent-pid`
and `--preadmit-parent-birth` arguments, executes O(1) local `session-state`
liveness and single-session mux admission under local file-lock custody (without
waiting on `status-monitor` RPCs, host-wide process-table scans, or fleet mux
inventory sweeps), reuses a verified content-addressed headed Session Host
bundle cached outside removable runtime slots (`.headed-runtime-cache`), and
emits a one-shot `--startup-manifest` file that the coordinator atomically
claims via rename before spawning Copilot. The shell holds both fences until
real native ownership (`inuse.<pid>.lock` or bound `running` headed state) is
confirmed—retaining them through child exit if ownership remains unconfirmed—and
then records the authoritative `--phase spawned` receipt using a one-shot nonce
file while Copilot is already live in the pane. Older providers that do not
advertise `preadmitted-manifest-v1` retain the legacy loopback TCP `admit`
channel with bounded, path-scrubbed refusal reasons (including timeout
diagnostics). Missing admission or native receipts never restore or replay a
claimed seed, and uncertain return observations retain the actual exit code
independently.
Off-path Worktree Manager `pane_lifecycle start` notifications run
asynchronously while capturing the original installation identity and pairing
with monotonic per-pane `--record-terminal-tombstone` end records so a fast pane
exit cannot be resurrected by a delayed start and never clobbers live sibling
panes or newer successor incarnations.
Ordinary no-seed native setup uses its retained setup record for this same
backend path when the selected provider advertises support; custom no-seed
commands retain their original direct invocation.
Native callbacks allow ten seconds for the current runtime call. On Windows,
`--describe-contract` discovery, JSON `--phase setup`, and JSON `--phase prepare`
(both headed `headed-live-owner-v1` and non-headed) allow thirty seconds to cover
Windows cold Python startup (such as ARM64 or Defender scanning) as well as
headed preparation's copied coordinator build and separately bounded
fifteen-second support probe. JSON `--phase setup` replies also include the
version-1 contract descriptor so `native-seed-boundary.ps1` caches capability
discovery for that exact runtime slot and avoids a second cold Python
`--describe-contract` spawn (falling back to `--describe-contract` if absent,
invalid, or if the active runtime slot changes). Only preparation options before
the native argv delimiter (`--`) select this budget (and `--describe-contract`
only as the sole argument). POSIX retains ten-second finite preparation because
its headed construction belongs to foreground exec. Expiration or a stalled
post-exit output drain still kills the finite provider's child tree and retains
unconfirmed state without retry. Windows records structured timeout diagnostics
and the timeout reason in the caller's diagnostics and existing setup log
before returning no reply. A `--describe-contract` timeout (process wait or
output drain) is never cached as unsupported and never downgrades `--phase
prepare` or ordinary no-seed native setup to direct or non-headed execution;
both stop with exit code `3` without starting a backend or retrying. This does
not change the separate pane lifecycle or mux-query deadlines, nor qualify
native startup latency.
Finite receipt and seed direct fallbacks import their canonical registered
writer, retaining the shared authority checks rather than loading unrelated
mutation owners. Monitor-path compatibility uses an already-loaded CLI module,
never a full command-surface import just to find the receipt lock.
Consoleless redirected output uses asynchronous byte forwarding with inherited
stdin; a real terminal retains direct unredirected streams. Kernel child/task
waits recover a failed output destination by draining its remaining pipe,
without polling or suppressing the actual exit callback. Finite helpers and
the backend use PowerShell's explicit filesystem location rather than inheriting
a potentially different process directory. Direct executables and normalized
PowerShell backend scripts use these finite phases, removing the final Python
waiter too. Batch backend launchers retain the legacy invocation to preserve
their shell semantics; they are not installation-survival qualified.
Normal setup return records its real backend result; an interrupted setup
records an unknown outcome rather than inventing a child exit. Missing end
handlers remain quiet and do not change the result. Native terminal/Ctrl+C,
actual installation-removal, mixed-generation and POSIX acceptance remain
separate gates; copying assets or passing fixture tests does not close them.

Ordinary cold `embody` now composes with that same staged final-invocation
boundary for direct Copilot and recognized setup, rather than launching a blank
client and scraping its input rails. The outer mux response is explicitly
native-startup-pending, not prompt consumption; only the existing invocation
owner claims/settles the seed. Custom/unrecognized launch shapes keep their
terminal fallback, selected before effects. Deferred Bridge acquisition and
already-live delivery retain their existing owners.
### Optional standalone runtime reconciliation

Standalone `session-lifecycle` keeps optional runtime planning off its foreground
path: after the registration and static-guidance steps, the existing detached
`reconcile-plugins --repo ... --status ... --apply` child owns planning and apply
through the execution driver. This deliberately launches one helper per eligible
standalone pass even when there are no updates; the child's existing no-op and
equivalent-pending-request coalescing handles that case. It is not a zero-work
startup path.
Both session-local provisioning opt-outs and the foreground deadline gate remain
in force. The resident path retains its gated, per-repository preview worker.

`Background reconciliation launched` reports only child launch, not queue
acceptance, runtime readiness, maintenance completion, or cleanup. Existing logs
and provisioning status retain delayed failures; the next matching lifecycle can
report the previous failure. Foreground return does not prove detached work has
finished.

### Current session, conclusion, and succession (the head pointer)

For stopping or recovering Copilot, follow
[stop and resume](session-stop-and-resume.md). Process exit ends an activation,
not the conversation or head assignment. Operating policy reserves conclusion
for worktree finalization or explicit successor handoff; the primitives below
describe available mechanisms, not permission to conclude dormant sessions.

A worktree is a *series of sessions*, not a single one. Its record carries an
append-only lifecycle ledger; timestamps describe observations, while monotonic
integers allocated under the record lock determine ordering:

- **`SessionEntry.activations[]`** — every start/resume-to-end association
  interval, each with an ordinal, event timestamp, owner-recorded timestamp, and
  source. Duplicate start/end hook delivery is idempotent. The legacy
  `started_at`/`ended_at` pair remains as a compatibility summary, but a resume
  never overwrites the original start.
- **`SessionEntry.state`** — `active` (default; a stopped/ended session is still
  *active* i.e. resumable until concluded), `handed-off` (concluded into a
  successor), or `concluded` (deliberately finished / sunset). **Conclusion is an
  asserted act, never inferred from liveness.**
- **`SessionEntry.successor` / `predecessor`** — the durable **two-way chain**, so
  the lineage of sessions in a worktree is traversable in both directions.
- **`SessionEntry.relation_revision`** — the last lifecycle revision that
  changed this session's own binding, conclusion, head role, or lineage. It lets
  reciprocal session projections reject stale out-of-order writers without
  rewriting every historical session whenever an unrelated relation changes.
- **`handoffs[]` / `handoff_counter`** — an incrementing ledger of handoff
  intents. Each entry has a stable external token, one predecessor, and an
  eventual exact successor. A new session can claim only the token it was given;
  it never adopts "the newest pending handoff." Each entry also carries
  **`live_cutover`** (default `False`): whether the opener intends the resident
  status-monitor to auto-spawn a successor pane and retire the predecessor for
  it. Recording a handoff at all (so lineage is trackable, and a
  manually-consuming successor can later be promoted to head via
  `link-succession`) must never by itself risk an unwanted automatic spawn — the
  monitor's own spawn-eligibility gate
  (`status_monitor_runtime._monitor_pending_handoff_request`) requires this
  field to be `True`, not merely the entry's existence (context-handoff's
  `mode: manual-only` vs `auto` maps directly to this flag, not to whether the
  entry gets recorded at all — see the `context-handoff` plugin's own `triggerHandoff`
  for the caller side).
- **`head_transitions[]` / `lifecycle_revision`** — the authoritative,
  replayable changes to the current session. `head_session` and `head_revision`
  are materialized caches repaired from the highest valid transition revision.
  Legacy records with no transition ledger retain their historical fallback
  until the next lifecycle write seeds a `legacy-import` transition.

Ground-layer transition primitives (in `tracking.py`) — higher layers call these
and **derive** from `resolved_head_session` rather than keeping a rival "current"
notion (per the vision's *derive-dont-duplicate*):

- `set_head_session(record, sid)` — assert a tracked session as the head (used
  when a caller adopts / takes over a worktree).
- `conclude_session(record, sid, state=…)` — mark `concluded`/`handed-off`;
  clears the head when that session was current. It never guesses a replacement
  from session order.
- `open_handoff(record, old, token)` / `link_handoff(record, token, new)` —
  number a handoff intent, then atomically link its exact successor and append
  the new head transition.
- `link_succession(record, old, new)` — write the two-way link, conclude the
  predecessor (`handed-off`), and move the head to the successor through the
  same numbered ledger.

`register_session` (the sessionStart hook) initializes a vacant head. It can
also reclaim the head when the prior session is provably dead, when verified
locks show both sessions share a process and no other process may still hold
the prior session, or when the prior session ended in the same pane and has no
other verified live process. Otherwise, registration records the second
session without moving the head. Non-interactive prompt hooks do not register
unless they carry explicit handoff authorization or a pending handoff token.
A `bind-session --handoff-token <token>` call claims one exact
pending handoff and performs the predecessor conclusion, two-way link, handoff
state change, and head transition atomically.

Resident session discovery preserves the head read from the authoritative
record under its lock, not a head cached earlier in the catalog cycle. Observing
an old process cannot adopt any non-active session as head. Cancelling
an unclaimed handoff restores only its latest rightful predecessor; rebinding
that same session must not displace a newer yielded lineage. Historical damage
to that lineage is repaired through explicit `link-succession` with both known
session identities, never by editing state files or treating discovery as consent.

When a launch carries an opt-in profile-assignment token, the same registration
also binds the pending assignment to the actual session id. Ordinary resume
looks up that bound assignment and rebuilds the launch with the same ordinary
profile without advancing the bag. A handoff cutover deliberately requests the
`handoff-cutover` lane and therefore draws a successor generation only while the
policy is armed.

`deregister_session` (the sessionEnd hook) consumes the hook payload just like
sessionStart. It resolves by payload cwd, then by exact previously registered
session id across projects, and closes the latest open activation interval. It
does **not** conclude the session or move the head: an exited session remains
resumable until an explicit lifecycle transition says otherwise.

Registration's existing exact-session `worktree-binding.json` stamp can include
`project`, `creationNonce` and an optional `sessionActivation` observation. The
association contains no machine or environment naming fields. Ordinary stamps
replace legacy naming fields without a migration; consumers derive current
execution naming from the reporting process and machine configuration.
The writer holds nonblocking record-sidecar ownership through its uncached
project/worktree/incarnation/lifecycle/head recheck and atomic publication.
`sessionActivation` version 1 records the latest unique open interval's
`ordinal`, `startedAt`, `startRecordedAt` and exact `sourceIdentity`. Missing,
ambiguous, ended, pruned or saturated source evidence omits that observation;
a pending candidate alone does not establish an activation. Non-head sessions
can have qualified observations. These fields are optional evidence for
handoff receipts, not head authority or proof of a later running process.

### Reciprocal bound and controller projections

Each session with a changed bound relation receives a versioned
`agent-worktrees.json` sidecar in its exact Copilot session-state directory.
The sidecar is a **rebuildable projection**, not another lifecycle authority. It
contains the project/worktree identity, per-session relation revision, asserted
lifecycle state, head role/revision, and predecessor/successor lineage already
owned by the worktree record.

Lifecycle changes mark only the sessions whose relation changed. After the
authoritative YAML record is persisted, `save_record` flushes those exact
session IDs through a sidecar-scoped cross-process lock and atomic replacement.
An unrelated historical session is not rewritten when another session starts
or hands off, which keeps hook cost and synchronized-session churn bounded by
the changed relations rather than by worktree age.

Projection persistence is fail-open: a missing session directory, unsafe
link/reparse target, restored rescue marker, corrupt path, lock failure, or I/O
error cannot roll back the authoritative lifecycle operation. Corrupt
same-version JSON can be rebuilt from the record; an unsupported newer schema
is preserved untouched. The current reader release accepts schema v2
completeness metadata and compact tombstones while continuing to emit schema
v1; encountering v2 on a write path is an explicit blocked projection update,
never a downgrade. Exact session-directory identity rejects case-folded
or short-name aliases as well as link/reparse escapes while accepting canonical
extended Windows paths. Reads are capped before allocation, writes are
deterministic and skip semantic no-ops, POSIX files and runtime directories are
private, and temporary staging lives outside synchronized session directories.
Additive unknown fields survive same-version relation updates. The writer reports
`written`, `current`, `blocked`, or `deferred`; only deferred relations remain
dirty for a later save retry, while a newer unsupported schema is deliberately
blocked without repeated write attempts.

Schema v2 requires explicit `history_complete`, `overflow`,
`omitted_relations`, `tombstone_overflow`, `tombstone_sequence`, and
`relation_tombstones` fields. Overflow uses `omitted_relations: null`; complete
relation sets use zero. V2 tombstones are opaque
`{key_sha256, relation_revision, sequence}` records. `key_sha256` is SHA-256 of
the UTF-8 compact JSON array `[project,worktree_id,role]`, encoded with
`ensure_ascii=true`, separators `(",", ":")`, and no trailing newline.
`tombstone_sequence` is at least the maximum retained tombstone sequence.
Readers validate these fields and expose relation-set and tombstone-fence
completeness separately.

Controller identity is a separate, bounded authority on `WorktreeRecord`.
`controllers[]` holds at most 32 typed relations; each carries a worktree or
session kind, source (`owner-ref`, `caller-worktree`, `parent-session`, or
`explicit`), canonical ClaimRef when available, exact controller session ID
when known, active/ended state, created/ended timestamps, and a per-relation
revision allocated from the monotonic `controller_revision` counter. Active
relations are protected by the bound; older ended history is displaced first.
An explicit repair may remove a relation, but the nonzero record revision keeps
retained legacy creation fields from recreating it on the next load.
Malformed or future declared controller state is preserved opaquely across
ordinary saves. Valid relations remain readable, but controller mutation is
refused until an explicit repair can replace the unsupported authority.

New records derive initial controller identity from the creation metadata they
already receive. A qualified `owner_ref` is preferred, a same-worktree
`caller_worktree` enriches rather than duplicates it, and `parent_session`
supplies the exact session or stands alone for a caller outside any worktree.
Legacy records retain their existing creation fields without deriving or
persisting controller relations during ordinary reads or saves; explicit
`backfill-sessions` or `doctor --fix` owns that later migration under the
record lock. The migration derives only from the existing `owner_ref`,
`caller_worktree`, and `parent_session` authority, leaves opaque or invalid
controller metadata report-only, and retains the legacy fields for older
readers.
An empty controller model emits no new YAML and therefore preserves the legacy
common-case bytes.

When an exact controller session is known, only that session is marked dirty.
After the child record persists, the writer upserts a `role=controller`
relation into that exact session's sidecar, or retracts the relation after an
explicit authoritative removal. The projection key includes the role, so one
session can be bound to its own worktree while controlling several child
worktrees without either relation replacing another. Ending a controller
projects terminal state rather than changing binding. Removal leaves a bounded
per-key revision tombstone in the sidecar, preventing a delayed older upsert
from resurrecting the relation.

Controller mutation helpers acquire the worktree record lock, reload the full
authoritative record, allocate the next revision, and save that fresh object.
This serializes concurrent controller changes without rolling back unrelated
newer worktree state. The `save=False` form exists only for callers that already
hold the same record lock through the final save.

Controller metadata is additive on worktree JSON rows, `head-session`, and a
worktree-scoped `list-sessions` envelope. Picker normalization passes it through
but does not consult it for ACTIVE classification, resume targeting, occupancy,
liveness, or the asserted head. Those surfaces also carry derived
`controller_findings`: an exact controller session follows only explicit
successor and handoff links to a unique active terminal session. Forks, cycles,
missing records or session trees, concluded controllers without successors,
unsupported schemas, and remote controllers remain explicit findings rather
than guessed targets. A restored projection is usable only as a read-only hint:
its exact session ID, unique bound project/worktree identity, relation revision,
head revision, and known bound fields must match the current authoritative
record. Foreign, stale, newer, colliding, or multiply-bound restored state stays
an explicit report-only finding.

Worktree JSON additionally carries one normalized `reciprocal_relation`
presentation object. Its `binding` and `control` members remain orthogonal, so a
worktree can be both locally bound and controlled from elsewhere without
turning the controller into its head. The top-level presentation `state`
summarizes `bound-here`, `controlled-elsewhere`, `handed-off`, `terminal`, or
`ambiguous` (`unbound` is the legacy/no-relation baseline). Controller
navigation actions name an exact project/worktree/machine target only when one
active target is unambiguous; restored, unsupported, incomplete, stale, or
unknown findings are inspect-only. This object is advisory display data: it
does not change classification, liveness, occupancy, cleanup, or resume
authority.

Two detail surfaces expose the same authority for graph and visualization
consumers without enlarging the Picker's hot list payload:

- `worktree-lineage --worktree <id> --json` renders one bounded authoritative
  record as sessions, head transitions, handoffs, controller relations,
  normalized reciprocal state, exact-session projection health, and a graph.
  Explicit forks, cycles, missing referenced sessions, and concluded terminal
  chains remain findings rather than guessed edges.
- `session-lineage --session-id <id> --json` reads only that exact session's
  `agent-worktrees.json`, validates each retained relation against its
  authoritative worktree record, and preserves restored provenance, tombstones,
  unsupported/invalid state, and projection overflow. An incomplete projection
  is never presented as the session's complete controller set. Embedded
  worktree summaries mark presentation unevaluated rather than reading any
  other session projection or misclassifying missing evaluation as ambiguity.

Neither command enumerates the live session-state root. Corpus-wide graphing
continues to consume synchronized session archives or an index produced during
synchronization.

The explicit `backfill-sessions` and `doctor` paths also audit known bound and
controller relations by exact session ID. A per-run projection budget bounds
the work. Local missing, stale, or corrupt same-version projections can be
rebuilt with `--fix`; restored trees remain read-only even when their hints
validate. Unsupported newer schemas and incomplete/overflowed, ambiguous,
foreign, colliding, or newer projection state are never rewritten.

When `sessionStart` cannot establish an authoritative binding from the launch
binding, payload cwd, or mux ancestry, the existing registration context
producer reads only that exact session's projection. `session-recovery` exposes
the same bounded machine-readable report. Each projected relation must match a
current authoritative record and its role-specific revision vector before it
can produce a pointer. The result distinguishes bound-here, bound-elsewhere,
handed-off, local/remote controller, terminal controller, ambiguous, foreign,
stale, newer, invalid, and unsupported states. Recovery context never binds or
mutates: it tells the session what to verify and which explicit action is
appropriate.

The resident session reconciler repairs missed sidecar writes through a
separate fixed-budget queue. It acts only after a fresh mux catalog proves the
child worktree has no mux and exact session-lock reads prove no bound Copilot is
live. Each repair takes nonblocking record and sidecar locks, reloads the record,
and compares lifecycle, head, and controller revisions before writing. Verified
revision triples are remembered in a bounded cache, so current or permanently
blocked projections quiesce instead of consuming every later tick. Immediate
lifecycle writes remain the primary path; Picker/list demand starts the same
resident monitor before its derived data is needed, so there is no independent
scheduled reconciler competing for ownership while the machine is otherwise
idle. Operators that need a low-duty backstop can schedule the bounded
`reconcile-sessions` one-shot; it shares the resident reconciler and exits after
one configured record/session/projection budget.

Beyond the head bookkeeping, `register_session` also **re-seeds this session's
mux status-bar updater** (`_spawn_status_updater` → a detached
`status-updater` for `wt-<id>`). This is a best-effort, off-mux-safe side
effect that lets an attached long-lived session recover its status bar after a
deploy retires the prior updater, independent of a psmux/tmux attach/join — see
[cli-reference.md § Off the paint path](cli-reference.md#off-the-paint-path-status-updater-psmux--tmux)
(dotfiles #915). It is idempotent via the `@aw_updater` token guard.

**Cross-layer write interface — `conclude-session` / `link-succession`.** A
higher layer in its own venv cannot import `tracking.py`, so the two writes a
handoff needs are exposed as CLIs alongside the `head-session` read:

```bash
# Assert a session concluded; never guesses a replacement head.
agent-worktrees conclude-session --worktree <id> --session <sid> \
    --state handed-off --handoff-token <token>
# {"worktree_id": "...", "session": "<sid>", "state": "handed-off",
#  "head_session": "<sid>"|null}

# Write the two-way link explicitly (both ids known); concludes the predecessor
# and moves the head to the successor.
agent-worktrees link-succession --worktree <id> --handoff-token <token> \
    --predecessor <sid> --successor <sid>
```

Both resolve the worktree across **all** projects (a higher-layer caller's CWD
is unrelated to the worktree it acts on) and persist to that resolved record.
Unlike the fail-open `head-session` read, an unknown worktree/session is a real
error here — a mutation must not silently no-op. The live cutover opens the
numbered handoff when the brief is stored, then the successor claims that exact
token through `bind-session`; `link-succession` remains the explicit form for a
caller that already holds both ids.

**Safe terminal worker interface — `conclude-disposable`.** A higher layer that
explicitly owns a disposable worker class can conclude the exact recorded
allocation and optionally request exact-id managed teardown:

```bash
agent-worktrees conclude-disposable \
    --worktree <exact-id> \
    --session <exact-session-id> \
    --policy disposable-cli \
    --owner <allocator> \
    --remove \
    --json
```

The command accepts only an exact worktree id and an explicit policy.
`disposable-cli` retains its historical wire spelling but is interface-neutral:
CLI/ACP metadata neither grants nor vetoes conclusion. The distinct
`dispatch-attempt` policy requires exact allocation provenance. The operation
first preserves any live mux or bound Copilot
session. Once the worker is gone, it requires the supplied session to match the
worktree's asserted lifecycle head when one exists. Preservation gates run
before that exact session is concluded, so a skipped worktree remains fully
resumable. The checkout is then inspected under the shared worktree lifecycle
lock. The short acquisition wait is separate
from the stale-lock age, so contention skips rather than breaking a healthy
longer-running lifecycle operation. Pending handoffs, follow-ups, resource
obligations, pairs, open pull requests, branch drift, arbitrary dirty paths,
and local commits all produce structured skip reasons and remain untouched,
including generated overlays. A clean branch with zero commits ahead of the
configured upstream may remain behind without being rewritten.
Repository resolution uses the record and the legacy/default fallback; a truly
unknown repository is held. If the checkout directory is
already absent, any surviving local branch is still compared with its configured
upstream and preserved when it contains unique commits.

A successful conclusion converts the record to a managed, final worker while
preserving its effective interface. An unstamped legacy record retains its
previously derived interface through an explicit stamp before its kind changes.
Without `--remove`, it returns for a later managed-GC pass. With `--remove`, it
invokes that same managed-worktree sweep for only the exact id with zero idle
grace. The sweep independently re-checks final/unused state, live
session/mux/attachment, follow-up, activity knowledge, and idle grace. CLI
embodiment and final managed removal share the repository lifecycle fence. The
managed terminal record rejects late session registration, disposition changes,
and new resource claims before removal; Picker reconciliation also leaves that
terminal tombstone intact.
The final decision holds the record lock only for its metadata recheck, then uses
non-forced Git removal so a concurrently dirtied checkout is preserved. Lock
wait diagnostics use stderr and therefore never corrupt JSON command output.
Managed removal resolves each record's own repository, verifies the observed
branch and HEAD before reconciliation, and deletes the final branch ref only
with its expected old object id. It retains the tracking record if Git worktree
or branch removal fails, so cleanup remains retryable rather than converting a
failed removal into an invisible orphan.

**Cross-layer read interface — `agent-worktrees head-session`.** Because a
higher layer (agent-bridge, context-handoff) runs in its *own* venv and cannot
import `tracking.py`, the ground layer exposes its head derivation as a
read-only CLI:

```bash
agent-worktrees head-session --worktree <id> --json
# {"worktree_id": "...", "tracked": true, "head_session": "<sid>"|null,
#  "head_revision": 7, "pending_handoffs": [...],
#  "active": <bool>, "occupied": <bool>, ...}
```

`active` retains its compatibility meaning: a current session exists.
`occupied` additionally includes a pending handoff, so newer consumers can
distinguish an in-flight cutover from a live head. An **unknown/untracked**
worktree is not an error (`tracked:
false`, exit 0): a guard that cannot find a record must **fail open** and permit
the create, never refuse it. This is the sole sanctioned way for another layer
to learn "which session is current here" — it derives, it does not keep a rival
pointer (*derive-dont-duplicate*).

**Enriched session listing — `agent-worktrees list-sessions`.** The session
registry a consumer already reads to enumerate a worktree's sessions now carries
the same derived lifecycle, so a top consumer (agent-bridge → Neuron Forge) can
render a worktree **head-first** and badge the rest "no longer current" without a
second call:

```bash
agent-worktrees list-sessions --worktree <id> --json
# {"head_session": "<sid>"|null, "head_revision": 7, "handoffs": [...],
#  "sessions": [{"id": "<sid>", "state": "active"|"handed-off"|"concluded",
#                "is_head": <bool>, "activations": [...],
#                "profile_assignment": {...},
#                "interface": "cli"|"acp",
#                "origin": "user"|"system"|"delegate", ...}, ...]}
```

For machine-level consumers, `list-sessions --all-projects --json` reads every
adopted project's tracking directory and emits one row per session. Duplicate
registrations with conflicting provenance fail closed to
`interface=unknown`, `origin=unknown`, and `provenance_conflict=true`.

Each session entry gains `state` (the asserted `SessionEntry.state`; `active`
for legacy/backfill entries with no stamp) and `is_head` (marks the one session
`resolved_head_session` derives as current). When scoped to a single worktree,
`head_session` is also surfaced on the envelope. These are **derived** from the
same ground-layer record — a consumer reads them, it never recomputes a head of
its own.

Worktree completion is split into two explicit steps:

**Step 1 -- push-changes** (run by the agent during the session):
1. Squashes commits on the worktree branch
2. Rebases onto `origin/{default_branch}`
3. Validates core files
4. Fast-forward merges into local `{default_branch}`
5. Pushes to origin (with retry on rejection)
6. Updates tracking YAML to `status: pushed`

**Step 2 -- finalize** (run by the agent or post-exit hook):
1. Non-mutating validation that branch content is on upstream
2. Removes the worktree directory and branch
3. Updates tracking YAML to `status: finalized`

On push failure, the worktree is preserved and marked `status: orphaned`.

### Resource obligations -- the finalize accountability gate

Before finalize's content validation runs, an **obligation gate**
(`finalize.validate_and_finalize` → `_assert_obligations_settled`) asserts that
every outbound resource the worktree still owns is settled. This holds a worktree
**accountable** for what it allocated (cross-repo worktrees, borrowed CodeSpaces,
containers, bridge sessions) so finalizing never orphans unfinished work. (Effort
`resource-obligation-settlement`; the fabric-wide overview is in
[`../../../docs/architecture.md`](../../../docs/architecture.md#resource-obligations--accountability).)

- **Disposition on the claim ledger.** Each `tracking.ResourceClaim.state` is a
  disposition `∈ {active, at-rest, released, abandoned}` (`agent_worktrees.obligations`).
  `active` (and any missing/unknown value) **blocks**; `at-rest` (resource work
  safe), `released` (claim torn down), and `abandoned` (reclaimed by the sweep) do
  not. `at-rest ≠ released` — a resource can be safe yet its claim still held, or
  released without the resource being destroyed. For a leaseable resource the
  disposition mirrors onto the lease record's `context` (`disposition` key) for
  cross-machine visibility — populated by the resource plugin at settle/release
  (agent-codespaces at clean disconnect → `at-rest`) and read back by the reclaim
  sweep.
- **`session` claims are advisory, not gating (Phase 8, session-claim
  lifecycle).** `register_session`/`deregister_session` journal a `kind ==
  "session"` claim for the worktree's own live Copilot session, but this kind
  is explicitly excluded from the hard-blocking `unsettled` computation in
  `_assert_obligations_settled` — a live session never blocks finalize.
  `validate_and_finalize` settles the invoking session's own claim to
  `at-rest` before the gate runs, and `_advise_other_live_sessions` warns
  (never blocks) about any OTHER live session claim in the same worktree.
- **The gate is cheap + local + enforcing by default.** It reads only the owner's
  own `record.resources` for `is_unsettled` claims — O(claims), no traversal — and
  runs **before any destructive step**. `obligations.gate_mode()`
  (`AGENT_WORKTREES_OBLIGATION_GATE`) is `block` by default (refuse unless
  `--abandon`, which re-homes via `release_all_resources`); `warn` relaxes it to
  surface + proceed; `off` skips. (A value the operator *set* but we don't
  recognize degrades to `warn`, never enforcing on a typo.)
- **Incremental settlement (recursion collapse).**
  `tracking.settle_resource_claim` flips one claim's disposition; the
  cross-repo-worktree hook `_settle_parent_obligation` runs on a child's finalize
  and flips the claim its **parent** holds on it to `at-rest` (same-machine parent
  via `owner_claim_ref` → `project_dir(project)/worktrees/…`), so the parent's
  gate trusts the recorded verdict instead of recursing.
- **Terminal PR settlement.** PR status, ordinary reconciliation and finalization
  share the same provider/authority-checked observation path for all tracked
  PRs. A confirmed merge or closure releases that PR's resource claim after
  persistence, recording the actual terminal state in claim history. Cached
  closed entries remain eligible for a provider-confirmed reopen, which restores
  their open state and active claim in the same locked write. Cached merged
  entries with lingering live claims are rechecked; unavailable,
  foreign or unknown provider evidence cannot release them. A closed PR is
  never represented as merged, and this settlement neither certifies its
  source content as landed nor releases a parent claim on its child worktree.
  Head containment can heal display state but is not provider-terminal evidence
  for releasing an otherwise open PR resource.
  Both Picker reconciliation paths use the same eligibility and claim transition
  logic. Reopening a finalized owner preserves its prior completion history and
  refreshes the caller's lifecycle fields, so a later save cannot restore stale
  finality over an active PR obligation.
  A direct-push repository, which configures no PR provider, endpoint, target
  repository or credentials, can still track a hosted Azure DevOps PR by URL
  (`set-pr`). When the configured policy resolves no target for that PR, the
  same observation reads it read-only through the existing provider, without
  inferring or writing a publication setting, and only when the URL's project
  and repository match the repository's own `origin` remote and the response
  names that project and repository. Finalization, the nonfinalizing readiness
  observer and the pull-forward recommendation read it the same way. The
  observation takes no record lock for its Git and provider reads. Finalization,
  which persists inside its fence, reads first and then persists each answer
  only for a PR whose publication authority is unchanged since the read; a busy
  authority is skipped, never waited for. One reconciliation batch or decision
  reads each repository's Git remote once.
- **Ledger CRUD + reclaim.** `agent-worktrees claims {show,add,settle,release}`.
  `claims add --owner-ref <machine/project/worktree_id>` journals onto a
  **cross-project** owner resolved by qualified ref (not the caller's cwd) — for a
  call-site whose cwd is not the owning worktree (e.g. agent-codespaces journaling
  a CodeSpace claim from the daemon's cwd). `claims sweep [--apply]` runs the
  never-wedge reclaim on demand; `claims orphans` / `claims cleanup [--apply]`
  list and act on the durable orphanage.
- **Never-wedge (`agent_worktrees.sweep`).** The reclaim sweep flips a
  provably-gone + provably-safe `active` obligation to `abandoned` (never
  `at-rest`), so a crashed/missed holder cannot freeze its parent. Per-kind
  verdicts: a **worktree** proves gone+safe from the child's record/branch
  (same-machine `claimant` liveness + squash-aware branch-merged check); a
  **leaseable** kind (codespace/container) reads the **disposition mirror** off
  the shared exclusion lease (`sweep.lease_disposition_of` →
  `obligations.from_context`), which resolves both the **missed-settle** and the
  **cross-machine** cases (the shared lease is the source of truth, so any
  machine's sweep reclaims its own stale claim). Reclaim is **explicit only** via
  `claims sweep`; finalize never auto-reclaims creator ownership. A
  `finalize --abandon --handoff-to <recipient-or-flow>` re-homes
  still-unsettled obligations to a durable **orphanage** (not dropped);
  selective `claims cleanup --worktree-id <source-worktree>` or `claims cleanup --claim-ref <ref>` accepts/reclaims them.
  Cleanup qualifies the actual receiving project/source record and its unique
  released claim before a destructive callback; the source must be finalized or archived,
  locally proven and free of a pending claim handoff. This also covers a retained
  source record after its checkout is retired, without trusting old machine
  labels. Missing/foreign/live source evidence and colliding orphan cleanup keys
  remain unsettled; an unavailable source record is not proof of disposal
  authority. The resource owner's independent reclaim and finalization checks
  still apply. Apply holds the existing per-source cross-process record exclusion
  from the fresh custody check through the bounded callback and per-entry orphan
  settlement, so claim reactivation cannot slip between them. This is a deliberate
  cleanup exclusion, not an ordinary metadata I/O hold or a persistent freeze.
  Preview takes no write lock. Contended claim verbs return the existing
  version-4 `rejected` result before mutation, including to older callers,
  rather than reporting an unknown outcome; already-released parent settlement
  remains a non-mutating no-op without reacquiring that source's write hold.
  *(Phases 4–6 complete; effort `resource-obligation-settlement` closed.)*
- **Derived output claims (`agent_worktrees.derived_claims`).** A producer that
  creates a regenerable directory inside the checkout journals it as a
  `derived` claim (`claims add derived <path> --creator <tool>`), writing a
  `.derived-claim.json` marker whose worktree id + nonce match the ledger
  entry's note; a pre-existing directory without that proof is never adopted.
  The claim blocks finalize through the same kind-agnostic gate, and nothing
  deletes it implicitly: finalize never removes the directory and the sweep
  skips the kind. Only the owner's explicit, single-path
  `claims settle <path> --reclaim` deletes it (via `gc.remove_tree`), after
  re-checking the marker/nonce, checkout containment, Git-tracked contents,
  links/reparse points (never followed) and live-process use; any failure
  refuses and leaves the claim open. `claims release <path>` keeps the
  directory and drops the claim.

### Recovery Mode

```bash
my-project -Recovery    # Windows
my-project --recovery   # Linux/WSL (also accepted on Windows)
```

Skips vault credential loading for debugging broken bootstrap
infrastructure.

### Handoff cutover lifecycle: the 13-stage trace

A handoff cutover (a worktree's Copilot session replaced by a successor
without losing the operator's place) crosses `context-handoff` (arms the
handoff), the resident status monitor (claims, spawns, and retires panes),
and the mux/launcher layer -- three components, none of which alone can
answer "what actually happened, in order, for this worktree?" (effort
`handoff-cutover-lifecycle-journal`). `activity.py` defines a canonical
13-stage vocabulary (`HANDOFF_STAGE_MAP`) layered on top of the existing wire
event names, so no event was renamed:

| # | Stage | Emitted by |
|---|---|---|
| 1 | `worktree_created` | `cmd_create` |
| 2 | `mux_session_assigned` | `mux_attached` (launcher) / `mux_new_session`/`mux_new_window` (programmatic cutover) |
| 3 | `copilot_invoked` | the setup launcher's final exec point, **or** `copilot_invocation_attempted` for config-driven/legacy setup paths that never reach that emitter (a coarser mark that does not itself prove Copilot was actually invoked) |
| 4 | `session_start_bound` | `cmd_register_session` (sessionStart) |
| 5 | `status_reported` | the first status-report write in a session |
| 6 | `handoff_triggered` | context-handoff's `trigger_handoff` |
| 7 | `handoff_host_acknowledged` | the status monitor's claim, gated to `outcome="acquired"` only |
| 8 | `handoff_successor_spawn_started` | emitted before success/failure is known, so a killed spawn still leaves a trace; the terminal outcome stamps a distinct event name at the same stage -- `handoff_cutover_spawn` on success, `handoff_successor_spawn_failed` on failure (whose `spawned_nothing: true` marks a failure that provably opened no pane or process, the one kind the status monitor retries, up to three attempts per handoff) |
| 9 | `handoff_successor_session_start_bound` | the successor's own sessionStart |
| 10 | `handoff_successor_claimed` | the successor declares itself new head |
| 11 | `handoff_pickup_confirmed_predecessor_closing` | the predecessor retire path, gated to `outcome="gone"` only, **or** the successor-link path's own direct emission of this event name (ungated) |
| 12 | `session_end_bound` | the predecessor's sessionEnd |
| 13 | `handoff_complete` | the runner's final confirmation |

Stage 7 is gated: `handoff_cutover_claim` only stamps `stage`/`stage_name`
when `outcome="acquired"` -- a duplicate/failed claim attempt is recorded as
its ordinary event but never misrepresented as that stage's success. Stage
11 has two distinct emitters with different gating: `handoff_predecessor_retire`
is gated to `outcome="gone"` only (a retire that left the pane running,
`outcome="left-running"` or `"identity-mismatch"`, is recorded but not
stamped as stage 11), while `handoff_pickup_confirmed_predecessor_closing`
is a separate, ungated event emitted directly by the successor-link path
and always stamps stage 11 when it fires.

**Two stores, two lifetimes.** Every stage-mapped `log_event()` call writes
to the machine-global rolling `activity.jsonl` (7-day retention, see
`activity.py`); a record that actually gets stamped with `stage`/`stage_name`
also write-throughs, best-effort, to `handoff_trace.py`'s durable,
per-project/per-worktree, lock-guarded store at
`~/.agent-worktrees/logs/handoff-traces/<project>/<worktree-id>.jsonl` --
namespaced by project because worktree ids are only unique within one
project. The write-through only fires when an active project and worktree
id are resolvable at call time *and* the event was actually stamped -- a
gated attempt (`handoff_cutover_claim` with `outcome != "acquired"`,
`handoff_predecessor_retire` with `outcome != "gone"`) never carries a
`stage` field, so it lands in `activity.jsonl` only and is lost once that
rolling log rotates past it; an ambient context with no resolved project/
worktree id likewise records `activity.jsonl` alone. The durable store is
exempt from the rolling log's retention window for events that *do* reach
it, so a slow-to-audit handoff's successful stages can still be re-traced
after `activity.jsonl` has rotated past its stage-1 event -- but a gated
failure/retry signal (already-claimed, left-running, identity-mismatch)
is not among them. `remove_trace()` deletes a worktree's file when its
tracking record
is removed, so a reused worktree id never inherits a stale predecessor's
trace.

**Bounded incremental log reads.** Activity and handoff-trace readers keep
process-local cursors for up to 64 recently read files. A read consumes only
the file size observed at open, so a continuously appending writer cannot keep
that read running indefinitely. Subsequent appends decode only new bytes;
incomplete trailing records are revisited when more bytes arrive. Fixed-length
snapshot views share appendable history without copying earlier record references
or changing a snapshot already being consumed. File identity comes from the open
handle, using the native Windows file ID rather than zero-valued legacy `fstat`
identity fields. Atomic
replacement, truncation, and same-size modifications reset the cursor.
Writers append or replace atomically rather than editing earlier bytes and
then growing the same file. Public readers independently copy their final
selected events, so caller mutations never alter cached history. Exact activity
filters share lazy indexes by field combination (up to eight per file), not by
individual worktree or event value. Appends index only new complete records;
provisional EOF records remain separate until completed. Tail-limited queries
without a time cutoff select only the final matching records before iteration
and copying, avoiding repeated full-history filtering during monitor sweeps.
Trace writers initialize their lock-file sentinel only after acquiring the
advisory lock, avoiding a first-write Windows byte-lock conflict; failed trace
appends remain best-effort but emit a diagnostic warning.

**Diagnosing a stuck cutover today.** `agent-worktrees handoff-trace
<worktree-id|session-id> [--project <name>] [--token <handoff-token>]`
now renders the ordered 13-stage sequence from the durable
`handoff_trace.read_trace()` store, falls back to `activity.jsonl` for
recent events, and visibly marks missing stages. It also surfaces
`predecessor_session_id` / `successor_session_id` from the surviving
session-state `handoff-request.json` records when those records still
exist. The broader "write a full `handoff-trace.jsonl` into both session
folders" archive embellishment remains deferred; the durable per-worktree
trace is the archival source of truth today. Alongside it, these commands
are safe to reach for immediately:

- `agent-worktrees handoffs-check [--worktree-id <id>|--all] [--execute] [--json]`
  -- diagnoses (and, with `--execute`, retires) an unretired handoff: a
  spawn is recorded with no matching successful `handoff_predecessor_retire`
  event (`_pending_handoff_retire_requests` accepts either
  `handoff.successor` -- linked/authoritative -- or `handoff.candidate` --
  sessionStart-associated but the handoff still pending -- so this also
  catches one that should retire before the cutover is fully linked, not
  only a fully confirmed one). **The read-only report does not itself check
  whether the pane is still alive** (no `_mux_pane_alive()` call in the
  finding path) -- it reports every unretired-per-the-log case as a
  candidate, including one where the pane already exited or was removed
  without that event ever being logged; `--execute` is what actually
  attempts the live retirement (using the resident monitor's own
  choreography, which does check liveness) and is the step that resolves
  whether a reported finding was real. Read-only without `--execute`. **It
  does not diagnose a host acknowledgement with no successor pane at all**
  (no `handoff_cutover_spawn` was ever recorded for the token) -- that "ack
  but no pane" case has no dedicated diagnostic yet.
- `agent-bridge handoff-check [--worktree-id <id>|--all] [--execute] [--json]`
  -- a thin passthrough that shells out to `agent-worktrees handoffs-check`,
  forwarding `--execute` the same way; only usable when `agent-worktrees` is
  also resolvable on `PATH` (it fails closed with a clear error otherwise --
  `agent-bridge` alone does not implement the check/repair logic itself).
  **No usable project-scoping path for a neutral-CWD caller.**
  `agent-bridge`'s top-level parser rejects an *explicit* `--project` for
  `handoff-check` outright (`_guard_project_scope`: only `agents`, `create`,
  `machines`, and `send` consume that flag) unless it was injected by the
  `<repo> <slug>` router; and even a router-injected value is never
  forwarded to the child `agent-worktrees handoffs-check` invocation (which
  does have its own global `--project`/`-p`, but only when it precedes the
  subcommand on *that* command line). From a neutral daemon CWD unrelated to
  the target project, invoke `agent-worktrees handoffs-check --project
  <name> ...` directly instead -- `agent-bridge handoff-check` cannot be
  scoped that way.
- `health.find_orphaned_handoffs()` already flags "claimed but no live
  successor pane" as a class of bug; feeding it from the durable trace so it
  can name the *exact* stalled stage (rather than just flagging that one
  exists) is also open follow-on work.

## PR Attribution & Codenames

**The problem.** A PR opened by an agent needs a way for its own author, or
an unrelated maintainer, to trace it back to the worktree that produced it --
useful for resuming a stalled PR, or diagnosing one that looks abandoned. But
a public repo cannot publish raw machine names, worktree ids, or session ids
in PR bodies or branch names -- that's facility-internal topology leaking into
a shared codebase. The system resolves this tension with a **hidden PR
marker** whose content is governed by the `pr.source_attribution` config key,
plus a `codename` -- a random, public-safe label assigned to every worktree at
creation time -- as the informationless-by-decoding handle that marker can
safely carry.

**Three modes**, set via `pr.source_attribution` (full field-level detail:
`docs/config-reference.md`):

- **`"codename"` (default, codename-attribution-by-default).** `create-pr`
  embeds `<!-- agent-worktrees:source codename=<name> -->` -- no machine,
  worktree id, session id, or SHA. The marker decodes to nothing on its own;
  it is only useful as a lookup key back into the *originating* machine's
  own tracking store, via `resolve --codename` or `embody --codename`. This
  is the right default for any repo whose PRs are visible outside the
  facility. When the worktree that opened the PR is itself an outbound
  resource claimed by ANOTHER worktree (`tracking.WorktreeRecord.owner_ref`
  -- e.g. a child worktree spun up to do work on behalf of a different,
  calling repo's session), the marker also carries an optional
  `root=<name>` field: the ROOT ancestor's own codename, resolved by
  walking the `owner_ref` chain (`agent_worktrees.root_chain`). This is
  purely another worktree's own already-public-safe codename -- never a raw
  identifier -- and is omitted whenever the chain has no owner, steps onto
  a different machine, is cyclic/too deep, or the resolved root's own
  codename isn't safe to publish per its own provenance gate -- including
  when the root repo itself has chosen `false` (full anonymous opt-out):
  its codename is never exposed via someone else's marker either. A root
  in `true` (raw-marker) mode already accepts full exposure on its own
  PRs, so its **built-in** codename still publishes here too -- but a
  **custom**-wordlist codename does not: `true` is a closed-circuit
  setting for that repo's own PRs, not cross-repo consent to publish a
  custom alias (not inherently public-safe) into a different, possibly
  public child repo -- that still requires the root to have explicitly
  selected `"codename"` mode specifically, with its own opt-in. A root
  worktree (no `owner_ref` at all) never gets a `root=` field pointing at
  itself. **This decision is PERSISTED on first resolution** (a small
  per-worktree sidecar, keyed to the entire walked chain's own identity)
  and reused thereafter -- a later change to the root repo's config does
  NOT retroactively flip an already-decided `root=` field, matching this
  plugin's existing frozen-
  attribution guarantee for the primary codename. A worktree claim handoff
  or an id being reaped and recreated invalidates that persisted decision
  automatically, so a stale root is never returned forever.
- **`true` (raw marker).** Embeds the full raw identifiers (worktree id,
  machine, session, head SHA) directly in the hidden marker. Closed-circuit
  systems only -- never a public repo.
- **`false` (anonymous opt-out).** No marker at all.

**A third, independent layer: the encrypted identity marker (`enc=`).**
Alongside `codename=`/`root=` (never replacing either), the `"codename"`-mode
marker may also carry an `enc=<token>` field -- an AES-256-GCM-encrypted
blob (`agent_worktrees.identity_marker`) of the FULL raw identity (worktree
id, machine, session, head SHA, project, timestamp). The first four identity
fields correspond to the raw `true` marker; project and UTC timestamp are
additional encrypted metadata not carried by that raw marker. Only the holder
of a shared symmetric key can decrypt it; to everyone else it is opaque
ciphertext -- exactly as public-safe as `codename=` itself. Because of that,
it is emitted **automatically** under `"codename"` mode whenever a key is
configured -- no new per-repo opt-in is needed, mirroring how `root=` was
added. Scoped to `"codename"` mode specifically: `true` mode already
discloses the underlying worktree identity in plaintext (encrypting it alongside
would add ciphertext with no additional privacy value), and `false` (the
anonymous opt-out) continues to emit no marker of any kind, encrypted or
not -- an operator who explicitly chose full anonymity gets it, full stop.
The [local identity-vault setup flow](identity-vault.md) pins the configured
vault and protected cache in installation-scoped non-secret machine state.
Setup delegates all KeePass/key/cache operations through the owning vault CLI;
read-only status and fresh-process verification never unlock or create keys.
First-owner initialization is separately confirmed, create-only and never the
response to a cache miss or unavailable database.
Key custody uses one portable owner-level 32-byte key, never a per-machine
PR key. An explicit nonempty `AGENT_WORKTREES_IDENTITY_KEY` path overrides
file-based vault selection. Authoritative vault configuration lives in
installation-scoped `identity-vault.json` (the legacy
`AGENT_WORKTREES_IDENTITY_VAULT_*` environment overrides are retired, ignored,
and stripped by launchers, hooks, and subprocess wrappers). That source reads
its configured common entry (default `Identity/PR-attribution`)
with `--cache-only`; the synced vault holds the shared key, while each local
protected cache serves routine lookup without vault unlock.
Configured vault failure never silently falls back to a different key.
Without an explicit file override or persisted vault setup, the legacy OneDrive
file location remains compatible. File generation is only for file-key adopters and is refused
when vault sourcing is configured. Vault provisioning and cache population
are explicit; normal publish/decode never creates keys or unlocks the vault.
Missing keys omit the encrypted field with sanitized failure reporting.
Decrypt with `python -m agent_worktrees.identity_marker decode <token>`.
Windows tokens use portable AES-GCM through native CNG (including ARM64);
machine-bound DPAPI is used only for the local vault cache. The file-key
alternative remains lower-assurance than vault-backed custody.

**Resolution path.** `resolve --codename <name>` and `embody --codename
<name>` both resolve **locally first** (the codename is looked up in this
machine's own tracking store), then fall back to an **automated
cross-machine SSH scan** (effort `pr-attribution-codenames` Phase 3): every
other known, SSH-reachable machine is asked over SSH whether its own
tracking store recognizes that codename. A match on a different machine
**fails closed** -- it reports which machine and worktree id own the
codename rather than attempting a remote launch itself; resuming from there
means SSHing to that machine directly (or, in the future, an agent-bridge
dispatch).

**Accepted threat-model tradeoff.** The codename mode is
informationless-by-decoding, not unlinkable: the *same* codename recurring
across multiple PRs from the same worktree is still a correlatable signal to
an outside observer, even though no single marker decodes to anything on its
own. This is a deliberate, accepted tradeoff for the coverage the mechanism
buys -- not a gap to close.

**Branch-name leak class.** The hidden marker isn't the only surface that can
leak a private identifier -- the PR head's branch name is public too.
Whenever `source_attribution` isn't exactly `true`, `create-pr` hard-blocks
(never just warns) publishing a branch name that embeds a private worktree ID
or machine name. A codename-only ID can be used as a public alias when the
record's codename and publication provenance qualify. Machine names and
legacy machine-named IDs remain blocked. `attribution-audit` checks a repo's configured
`head_pattern` for this risk ahead of time. See `docs/config-reference.md`
(`head_pattern`, `source_attribution`) and `docs/cli-reference.md`
(`resolve`, `embody`, `create`, `list`) for the field- and flag-level
detail -- this section only covers the mechanism's shape, not its full
surface. The `worktree` skill's `references/pr-attribution.md` covers the
consumer-facing how-to, including the maintainer/reviewer path for tracing
an unfamiliar PR that isn't its own author.

## Terminal Integration

The interactive mux launch scripts and their per-session terminal-integration
scripts relocated to Worktree Manager's `bin/` in Phase 3b Sub-slice 2a Step 2
(efforts/active/worktree-manager-control-plane/phase-3b-mux-relocation.md).
agent-worktrees' **normal mux path** resolves that install live and no longer
ships or deploys its own copies there; the only packaged exception is the
Python-only non-editable fallback installer, whose release/preview payload
materializes a small manifest-declared copy set under `plugins/agent-worktrees/bin/`
so `deploy_wrappers()` stays self-contained when Worktree Manager is absent.
A `tabby-template.yaml` profile is the only always-deployed file remaining
here outside that packaged fallback.

| File | Platform | Description |
|------|----------|-------------|
| `session-options.sh` | Linux/WSL | Per-session tmux options the launcher stamps onto each session (status bar + behaviors); replaces a global `~/.tmux.conf` |
| `apply-mux-keybinds.sh` | Linux/WSL | **Opt-in** server-global tmux tuning (keystroke passthrough + `escape-time`); run by the user or a machine-restore flow |
| `session-options.ps1` | Windows | Per-session psmux options the launcher stamps onto each session (status bar + behaviors); replaces a global `~/.psmux.conf` |
| `apply-mux-keybinds.ps1` | Windows | **Opt-in** server-global psmux tuning (keystroke passthrough); run by the user or a machine-restore flow |
| `tabby-template.yaml` | Linux | Tabby terminal profile template (still deployed by agent-worktrees) |

The Windows installer generates **Windows Terminal fragments** at
`%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\AgentWorktrees\`
with profiles for each registered project (local + remote SSH machines).

## Multiple Projects

Register multiple repos on the same machine. Each gets its own config
directory (`~/.{project}/`) and binstub. The shared runtime is installed
once:

```bash
agent-worktrees register my-app --repo-dir ~/src/my-app
agent-worktrees register dotfiles --repo-dir ~/src/dotfiles
```

## Update Mechanisms

### Pre-Flight Auto-Update (opportunistic)

On **every** session launch the wrapper stages an agent-worktrees marketplace
pull in the background (`stage-update`) and, once the picker closes, joins and
applies it (`Invoke-UpdateApply` / `invoke_update_apply`): it runs the runtime
installer only when the staged download changed the payload (fingerprint diff)
or the deployed runtime version drifted from the payload, **and** the addressed
installation permits plugin-triggered publication. Managed or invalid deployment
policy retains the marketplace refresh but suppresses that runtime request,
including drift-only repair; the status retains its refusal and recovery
diagnostic. It then runs the pre-launch
self-update and a plugin reconcile. This path is deliberately lightweight -- it
only touches agent-worktrees -- so it is **not** relied on to fully update
sibling plugins or modules.

The `pre-launch` planner applies the same decision before emitting Worktrees'
own stale-runtime action, without suppressing unrelated configured repository
bootstrap actions. Healthy unchanged runtimes need no publication permission.
The native launcher repeats execution admission through
`reconcile-plugins --check-update` before a runtime action or a staged
installer spawn, including the detached path. It uses the same canonical
payload/root/context and deployment-policy check as in-process reconciliation,
not a shell-owned policy parser. Missing engine capability or an invalid
response skips that runtime action with an explicit readiness warning; it
does not abort launch, suppress unrelated actions or imply runtime readiness.

Skip with `--no-update` or `WORKTREE_NO_UPDATE=1`. The Picker reports
**Updates paused** for that launch and suppresses the refresh action, regardless
of a shared staged-update status written by another launch.

### Session Preferences and Machine Settings

Launching or resuming a worktree does not run `agent-machines restore` or
rewrite global Copilot settings. This applies to the pre-exec wrappers, custom
launch commands, normalized setup scripts, direct agent-bridge setup entry, and
recovery. Model, effort, and context preferences are applied only to the session
through CLI arguments; explicit arguments retain precedence over read-only
persisted defaults. Launch-time folder pretrust remains supported.

Explicit machine restore/setup and configured background maintenance retain
their settings-writing authority. The installed `reconcile-machine-settings.*`
helpers remain available to explicit callers, but are not part of launch.
Machines' `sessionStart` bootstrap reconciles runtime readiness, not declared
machine settings, and remains unchanged.

During an interactive launch the join + apply prints a **status line at each
waiting step** (joining the background download — the up-to-90s step most
likely to look "stuck" — inline re-download, installer, bootstrap-service
self-update, plugin reconcile) so the operator understands the otherwise-silent
post-picker/pre-mux pause instead of staring at a frozen screen. The lines are
gated to the interactive exec/refresh paths only: direct-dispatch subcommands
and `--stdio`/`--json` callers stay quiet (in `--stdio` mode the launcher's
`Write-Host` is already routed to stderr, off the ACP channel). Every step is
still written to the per-PID setup log under `$TMPDIR/worktree-setup-logs`
regardless.
Synchronous marketplace installers, bootstrap-service updates and reconciliation
actions share UTC line prefixes, monotonic elapsed/completion suffixes and the
same setup-log sink for both child streams. Already-framed nested lines are
retained unchanged. Failed or missing commands report their outcome and continue;
they do not suppress fresh planning or runtime re-resolution. Detached installers
retain their independent lifetime and are not covered by that synchronous sink.

### "Update available" -> the full update (picker refresh)

When the picker's version indicator shows **Update available** and you press
enter, the launcher exits with `action=refresh` and runs the **full**
`agent-worktrees update` (below) before re-execing the now-updated launcher --
*not* just the opportunistic apply above. This closes the gap where an
already-pulled-but-not-yet-deployed payload, or a sibling plugin/module, could
relaunch stale (dotfiles#443).

### Plugin Marketplace Update / `update` command

```bash
copilot plugin update agent-worktrees@copilot-extensions   # payload only
agent-worktrees update                                     # full, comprehensive
```

`agent-worktrees update` is the authoritative, comprehensive update. It:

When the standalone Worktree Manager is installed and passes its `--version`
health check, `agent-worktrees update` hands off to `worktree-manager update`;
the manager re-enters the in-plugin flow with `--no-manager`. If the manager is
absent or unhealthy, the in-plugin flow runs directly, so update never
dead-ends.

The in-plugin flow:

1. Pulls the agent-worktrees marketplace payload.
2. Refreshes **every** registered plugin payload (incl. payload-only plugins).
   After an authoritative catalog refresh, it uninstalls inactive installed
   identities that no longer exist in that marketplace. Active or
   activation-unknown identities remain fail-closed and are never purged.
3. Deploys the agent-worktrees runtime installer.
4. Updates sibling modules listed in `modules.json` (`agent-bridge` today).
5. Reconciles registered runtime plugins not covered by the module/self steps.
6. Fast-forwards the managed repo anchor(s).

**Quick skip (version-gated).** Runtime deploy steps skip a runtime whose **deployed
version already equals its (freshly-pulled) payload version** -- the `devN`
version tracks commit content, so an equal version means the runtime is already
current, and the (slow) re-deploy is skipped. The skip is conservative: an
unknown deployed version (no `deploy-manifest.json`) always re-deploys, so a
stale runtime is never left behind. Pass `--force` to re-deploy every runtime
unconditionally.

Successful comprehensive and staged engine application reconciles the consumed
`updater-status.json` record under the staging writer's existing lease. Publication
requires the same saved record, unchanged applied payload fingerprint and matching
payload/deployed versions; a concurrent stage or unsuccessful apply is not cleared.
Prepared-source application does not acknowledge an unrelated marketplace stage.
The standalone Picker also rejects historical availability when its recorded
payload version differs from the now-equal local payload/deployment versions.
That read-only fallback reports `idle`, not successful-update proof, and performs
neither acquisition, installation probes nor source hashing. It uses the engine's
already-selected installation root. A matching payload version remains ambiguous:
a newer same-version acquisition may still be pending even after the deployed
version advances. Same-version pending changes, actual runtime drift, paused
updates and live-checker precedence remain intact.
Rootless records belong only to the legacy installation directory, independently
of the caller's selected cell; successful acknowledgement records that root.
The staging status/lease pair is captured separately from the deployment target:
an ordinary launch can stage in legacy state while applying to a namespaced cell.
New records retain both writer paths, so staged application and read-only
live-checker indication preserve that lease even when the caller later selects
another context. The recorded status
path must still match; a copied record or legacy custom status with no recorded
lease remains unchanged with an explicit warning. Legacy default records still
use their existing default writer pair.
Both application paths retain that original writer lease rather than deriving
its location from the target root. If staging state cannot be resolved, or acknowledgement encounters a filesystem
or metadata error, an explicit warning preserves the independent runtime result.
The existing atomic writer and lease-release rules remain strict; no failed
acknowledgement is reported as successful or retried automatically.
Non-object version manifests remain unknown metadata, preserving pending
availability and the independent installation result rather than raising from
dictionary-only readers.

### Version-cutover reap and live-launcher protection

For the installer handover's exact admission, lock, busy-oracle and rollback
sequence, and its bounded structural logs, see the
[status-monitor drain audit](status-monitor-drain.md).

The explicit `status-monitor-restart` command returns nonzero when its spawn
attempt fails. Disabled and already-current cases still return zero, as does a
successful spawn; this exit status does not prove acquired monitor ownership or
serving readiness. The installer's separate cutover result handling is unchanged.

A version bump publishes a fresh `~/.agent-worktrees/versions/<v>` slot and
calls `status-monitor-restart` (`_restart_status_monitor`) from that new
slot's interpreter. Alongside reaping the singleton status-monitor's own
known pid, this calls `stale_runtime_reap.reap()`, which terminates **every
process on the machine** whose resolved executable is still under a
superseded `versions/<old>` slot (`procs.terminate_processes_under_executable`).
This exists to catch a one-shot CLI verb invocation (`list --json`, `status
--json`, ...) that wedges on a lock/IPC call and never exits on its own
(#4268 observed 18 such orphans for a single project over roughly two
hours) -- there is no per-invocation self-check, only this cutover-time
sweep.

That sweep is unconditional and machine-wide, which also makes it a hazard
for anything else still legitimately running under the outgoing slot at the
wrong instant: a live worktree launcher (`launch-session.ps1`/`.sh`)
repeatedly shells out to short-lived `agent_worktrees
resolve`/`activity-log`/`get` subprocesses throughout an interactive
session, and any one of those can be caught mid-flight by a cutover
triggered by a completely different, concurrent launch's own self-update
(#4454). `launch_registry` closes that gap: each launcher registers its own
root pid (one provable-liveness lock file per `(worktree_id, pid)` pair,
reusing `locks.py`'s pid + start-time token) as soon as it knows its
worktree id, via `agent-worktrees register-launch` -- called synchronously,
not the detached `activity-log` pattern, since the write must complete
before any later subprocess call in this run could become a reap target.
The reap forwards `launch_registry.active_launch_pids()` to
`terminate_processes_under_executable` as `protect_ancestors`: a candidate
descended from a registered, still-live root is skipped.

Protection is **bounded, not indefinite**: `procs.process_age_seconds()`
(via `GetProcessTimes`/`GetSystemTimeAsFileTime` on Windows, `/proc/<pid>/stat`
+ `/proc/uptime` on posix) gates the exclusion at
`_PROTECT_ANCESTOR_GRACE_SECONDS` (120s). A descendant older than that reads
as genuinely stuck -- the exact #4268 case -- and is reaped regardless of
its ancestor, so this protection cannot reintroduce the orphan-accumulation
bug it sits next to. An unmeasurable age fails closed (no protection):
protection is the exception path, so failing to prove "still fresh" must
never grant it.

### Version Checking

All three version sources must agree:

| File | Purpose |
|------|---------|
| `plugin.json` | Marketplace version detection |
| `pyproject.toml` | Runtime `--version` output |
| `.github/plugin/marketplace.json` | GitHub-hosted marketplace catalog |

See [docs/pipelines.md](../../../docs/pipelines.md) for versioning details.

## Picker Pivot Registry (Cross-Plugin)

The interactive Textual picker (`picker_tui/engine.py`) shows top-level
**pivots**. **Worktrees** is the home view; **Profiles** is hosted under the
right-aligned ⚙ Configuration menu (#1426); the old standalone **Maintenance**
view is eliminated -- its bulk Clean/Sync live as buttons on the Worktrees row
(#1427). Another plugin, installed in
its **own separate venv**, can contribute an additional pivot without
agent-worktrees importing its Python. Because each plugin installs standalone,
setuptools entry-points do not cross venvs; a **filesystem manifest registry**
does.

```
<plugin_root>/pivots/<name>.json          # the contributing plugin's own template
    { "label": "Tasks", "after": "Worktrees",
      "list": ["agent-dispatch", "inbox", "--machine", "{machine}"],
      "entry":   { "id": "id", "title": "title",
                   "worktree": "target_worktree", "badges": ["labels"] },
      "actions": [ { "label": "Abandon", "run": ["agent-dispatch", "abandon",
                     "{task_id}", "--permit"] }, ... ] }

~/.agent-worktrees/pivots/<name>.json     # single unversioned registration bridge
    { "plugin": "agent-dispatch@copilot-extensions", "template": "<name>.json" }
```


- **Discovery and reconciliation** (`picker_tui/pivots.py`): one classifier
  scans the directory at startup (and on `r`-refresh), validates every external
  command, and returns both active contributions and exhaustive findings.
  Entries are independent fault boundaries. A complete/absent scan withdraws a
  removed, malformed, disabled, or stale contribution; registry or entry I/O
  uncertainty retains only last-known state and never activates a fresh entry.
  `AGENT_WORKTREES_PIVOTS_DIR` overrides the location (tests, escape hatch).
- **Attributed materialization** (`ensure_pivots`, #2180): before runtime
  discovery, agent-worktrees resolves plugins that are currently enabled
  globally or in an adopted project, verifies their active live roots, and
  validates each root's shipped `pivots/*.json` template. Both readers accept
  the single stable, unversioned registration bridge at `<name>.json`
  containing only `plugin` and `template` -- no `schema_version`, no mutable
  `plugin_root`, no baked `list`/`actions` content, and no hash-suffixed
  filenames -- resolving `plugin` dynamically through `plugin_activation` on
  every scan so template edits, version bumps, and footprint moves never
  require rewriting the bridge file. During Phase 1 (expand-migrate-contract)
  rollout, materializers preserve any existing unversioned bridge in place
  while continuing to emit schema-v3 pointers for newly written entries so
  mixed-version updates and rollbacks to older readers never lose pivots;
  Phase 2 cuts writers over to the unversioned bridge once bridge-capable
  readers have rolled out.
  Cached installed payloads alone are never authority. Publication is
  exclusive-create when the slot is empty, or an atomic in-place refresh when
  an existing file is our own bridge or a legacy v2/v3/exact-known-v1 artifact
  for that `(plugin, template)`; an operator-authored or customized file, or
  one belonging to a different plugin/template, is never touched. Routine
  discovery never deletes registry files. Hash-suffixed legacy filenames
  (`<name>.<hash>.json`) are retired as inactive (`identity-mismatch`) and
  prunable via `doctor --fix --prune-pivots`.
- **Compatibility and diagnostics.** Known schema-v1 suite manifests and
  canonical-named legacy schema-v2 manifests remain active only while their
  contributing plugin is enabled and identity-verified, with a
  `legacy-unattributed` advisory and strictly lower deduplication precedence
  than canonical managed bridges; legacy schema-v3 pointers also validate
  against live roots and migrate in place to the unversioned bridge on the next
  materializing scan. Unknown schema-v1 manifests retain compatibility as
  report-only unknown legacy entries; unversioned manifests without bridge keys
  are operator-owned. Operational warnings are capped and fingerprint-
  deduplicated. `agent-worktrees doctor [--json]` reports the same classifier's
  findings exhaustively with exact report-only remedies.
- **Shipped list pivots (this repo).** Several plugins ship a manifest in their
  own `pivots/` dir (materialized from its verified active root by
  `ensure_pivots`), each a **zero-engine-change** `list` pivot that appears only
  while that layer is currently enabled and its command target is usable:
  `agent-dispatch` -> **Tasks** (`agent-dispatch inbox --machine {machine}`),
  `agent-bridge` -> **Bridges** (`agent-bridge agents --json`),
  `agent-codespaces` -> **CodeSpaces** (`agent-codespaces list --json`),
  `agent-containers` -> **Containers** (`agent-containers fleet --json`). Each
  CLI must print a **bare JSON array** of objects; the manifest's `entry` map
  pulls id/title/subtitle/badges out of each. This is graceful-capability-scaling
  in practice: adopt more of the fabric, get more pivots; adopt less, and the
  picker is never burdened by a pivot for a layer you don't have.
- **Configuration-gated visibility.** A list pivot may declare
  `visible_when.state_root_file` with a safe relative path. The host resolves the
  state root at most once per discovery pass, performs only a local file
  existence check, and omits the pivot until that file exists. Ungated pivots do
  not resolve the state root at all. This lets a plugin stay installed and
  enabled while its specialized UI remains absent for operators who have not
  configured it, without executing providers during tab discovery.
- **Data + actions** (`picker_tui/tasks.py`): the validated `list` command is run
  as a **subprocess** on a background thread, cached per
  machine, and expected to print a JSON array. `actions` argv templates are run
  the same way. Placeholders (`{machine}`, `{worktree}`, `{id}`/`{task_id}`,
  `{title}`, plus any entry field) are substituted at activation time. Data
  flows **only** through the contributing plugin's CLI -- never a cross-venv
  import -- so the seam stays generic for future pivots (Bridges, Containers, ...).
- **Worktree-row actions (cross-plugin, #B).** Beyond contributing a *pivot*, a
  manifest may declare `worktree_actions` -- a list of `{label, run, when?,
  confirm?}` that
  augment a **worktree's** Enter sub-menu on the built-in Worktrees view. This is
  how a layer reaches *into* the core view (a bridge's "Send message", a
  dispatcher's "Dispatch task here") without owning a pivot. `run` is an argv
  template substituted from the worktree's context (`{worktree}`/`{machine}`/
  `{env}`/`{repo}`/`{id4}` plus the record's fields); `when` (optional) gates the
  action to worktrees whose normalized record matches every field. Discovered by
  `discover_worktree_actions` from the **same** manifest dir -- **independent of
  `list`**, so a manifest may contribute only worktree actions (no pivot). A
  contributed label never shadows a built-in verb; the action runs as a
  subprocess (`tasks.run_worktree_action`) and the picker rescans after.
  `confirm: true` gates the run behind a native `ActionConfirmScreen`
  are-you-sure, the same gate every `confirm`-bearing action kind shares.
- **Configuration sections (cross-plugin, #B slice 2).** A manifest may also
  declare `config_sections` -- a list of `{label, run, confirm?}` that augment
  the right-aligned **⚙ Configuration** menu (which hosts built-in Profiles).
  This gives a settings-oriented layer a *home* under Configuration (an SSH
  layer an "SSH" entry, an MCP layer an "MCP" entry) without owning a pivot or
  touching a worktree row. `run` is an argv template substituted from **global**
  picker context (`{machine}`/`{repo}` only -- config sections are not
  per-worktree, so there is no `when` gate). Discovered by
  `discover_config_sections` from the **same** manifest dir -- **independent of
  `list`**, so a manifest may contribute only config sections. Built-in Profiles
  is always listed first; contributed sections follow in stable
  (filename, declared) order. Selecting a section runs it as a subprocess
  (`tasks.run_config_section`) and the picker rescans after; selecting Profiles
  still switches to that pivot as before. `confirm: true` gates the run behind
  the same `ActionConfirmScreen` are-you-sure as a worktree/task action.
- **Dispatch is kind-keyed, not index-keyed.** Built-in pivot logic switches on
  the pivot *kind* (`worktrees`/`maintenance`/`profiles`/`registered`), so an
  inserted pivot never renumbers the built-ins.
- **Placement** (`PIVOT_PLACEMENT`, keyed by kind) decides *where* a pivot is
  reached from: `left` rides the left ◀▶/`[ ]` cycle (the default); `config` is
  hosted under the right-aligned **⚙ Configuration** menu (Profiles lives here --
  user-local settings only, never repo-managed, #1426); `hidden` is an ordering
  anchor kept only so registered `after` hints still weave. Placement partitions
  the tabs **without** touching the `order_pivots` weave, so a registered pivot's
  `after: "Profiles"` keeps working even though Profiles left the left rail.

### Action kinds: external (CLI) vs internal (navigation)

An `actions` entry is one of two shapes:

- **External (default)** -- `{"label": …, "run": [argv…], "confirm": false}`.
  The `run` template is spawned as a subprocess (as above). This is the right
  choice for anything that *does work* (open, abandon, retry, …). `confirm:
  true` gates the run behind a native `ActionConfirmScreen` are-you-sure
  (Cancel is the gate's initial choice) rather than running on Enter.
- **Internal (picker navigation)** --
  `{"label": …, "kind": "internal", "verb": "jump-host", "args": ["{worktree}"]}`.
  No subprocess is spawned; the picker handles the `verb` itself against its own
  state. `args` (optional) become the template the handler substitutes. This
  exists because a subprocess **cannot** move the picker's cursor, switch a
  machine tab, or reveal hidden rows -- state a CLI has no handle on.

  Handlers live in `engine.PickerScreen._internal_pivot_action`; the registry is
  intentionally tiny and defensive (an unknown `verb` is a reported failure,
  never a raise). The first verb is:

  - **`jump-host`** -- navigate to the Worktrees view, switch to the host machine
    tab of the worktree named by `args`/`worktree`, reveal hidden if it is a
    bridge/system row, and highlight it (matched by **stable worktree id**, never
    a live list index). The same primitive backs the built-in *Jump to host*
    per-worktree action for bridge/system worktrees (#1424).

**Boundary (deliberate).** Modules contribute a *generic task-list* pivot plus
external/internal actions -- **not** arbitrary custom render surfaces or
in-process Python. The CLI-over-manifest seam is the cross-venv-correct answer to
"each plugin installs in its own venv"; richer per-module rendering is explicitly
out of scope (#1425).

### Modal-overlay registry → native `ModalScreen`s (the F4 migration, now complete)

The picker's dialogs (quit-confirm, the per-worktree submenu, the message peek,
the registered-pivot action menu, the ⚙ Configuration menu, the maintenance
menu, the Clean/Sync scope dialog, the options menu, the profile-apply confirm,
the progress spinner) *were* hand-rolled **modal overlays**: mutually exclusive,
each stored as a truthy instance attribute, and each with a key handler
(`_key_*`) and a render handler (`_overlay_*`). `PickerScreen._overlay_registry()`
was the **single ordered table** of `(state_attr, key_handler, render_handler)`,
and `_active_overlay()` returned the first spec whose state was set. Three call
sites derived from it -- `_dispatch_key` (dispatch), the background-dim decision,
and the render dispatch -- where each had previously hand-maintained its **own**
parallel list that could silently drift when an overlay was added. Consolidating
that behind one registry was the first slice of the incremental migration toward
Textual-native focus (#85 F): a single seam *before* converting individual
overlays to Textual `ModalScreen`s -- **extend, not rewrite**, per
`visions/picker`'s stability bias.

**That migration is now complete: all nine overlays are native `ModalScreen`s,
and the manual seam has been retired.** `_overlay_registry()` / `_active_overlay()`
are gone; `_dispatch_key` only ever runs for the top-level views (a native modal
sits above `PickerScreen` on Textual's screen stack and consumes keys itself),
`render` no longer dims/blits a manual overlay, and `on_key` lets global BINDING
keys bubble unconditionally. The dead manual-panel helpers (`_prow`,
`_blit_panel`) went with it. A guard test (`test_manual_overlay_seam_is_retired`)
asserts the seam methods no longer exist and that a nav key drives the main-view
selection directly. The slice-by-slice history below records how each overlay was
converted.

**First overlay migrated to a native `ModalScreen` (F4).** The quit-confirm
dialog is no longer a manual render/dispatch overlay: `_open_quit_confirm`
`push_screen`s a `QuitConfirmScreen(ModalScreen[bool])`, so Textual owns the
screen stack, the dim backdrop, focus, and key routing; the screen returns its
verdict via `dismiss(True|False)` and a callback runs `app.exit()` on quit. It
is therefore *absent* from the overlay registry (Textual, not `_dispatch_key`,
dispatches its keys). The remaining overlays stay on the manual model for now;
the registry is the seam that lets them convert one at a time. The real-framework
`pilot.press` harness validates the modal end-to-end (open on Esc/q, Stay/Quit,
`app.exit` only on confirm).

**Second overlay migrated: the Profiles Apply confirm (F4).** The
`ProfConfirmScreen(ModalScreen[bool])` replaces the `prof_confirm` manual
overlay by the same pattern: `_apply_profiles` computes the add/remove diff and
`push_screen`s the modal with the diff payload; the screen renders the
per-host `+`/`-` review and the destructive-regeneration caution, and returns
via `dismiss(True|False)`. On `True` the callback runs `_start_profiles_run(cf)`
(the diff is now passed as an argument rather than read back off picker state);
on `False` it is a no-op. It too is *absent* from the overlay registry. The same
`pilot.press` harness validates it end-to-end (Apply confirms and runs the
per-host progress, Esc cancels without writing).

**Third overlay migrated: the registered-pivot action menu (F4).** The
`TaskMenuScreen(ModalScreen[int])` replaces the `task_menu` manual overlay and
introduces the *list-menu* variant of the pattern: `_open_task_menu`
`push_screen`s it with the focused task's declared actions and returns the
chosen action *index* via `dismiss(int|None)`; the callback runs the selected
action (`None` cancels). Navigation (`up`/`down`, wrapping) updates the
highlight and the per-action description in place. It too is *absent* from the
overlay registry, and the `pilot.press` harness drives it end-to-end (open,
arrow to an action, Enter runs it; Esc/q/Tab cancel).

**Fourth overlay migrated: the ⚙ Configuration menu (F4).** The
`CfgMenuScreen(ModalScreen[int])` replaces the `cfgmenu` manual overlay by the
same *list-menu* pattern: `_open_cfgmenu` builds the item list (config-hosted
pivots first, then contributed Configuration sections), pre-selects the current
config-hosted pivot, and `push_screen`s the modal, which returns the chosen item
*index* via `dismiss(int|None)`; the callback switches to the selected pivot or
runs the selected section (`None` cancels). It too is *absent* from the overlay
registry, and the `pilot.press` harness drives it end-to-end (open, Enter selects
Profiles / arrow to a contributed section and run it; Esc/q/Tab cancel).

**Fifth overlay migrated: the Maintenance actions menu (`maint_menu`) → native
`ModalScreen` (F4).** The `MaintMenuScreen(ModalScreen[int])` completes the trio
of *list-menus*: it lists the actions available for the selected worktree set
(Sync / Cleanup / Finalize / Stop) with a live per-action description and returns
the chosen action *index* via `dismiss(int|None)`. Its **two** openers
(`_open_maint_menu` for the maintenance selection, `_open_wt_action_menu` for the
Worktrees-list bulk action) now share `_push_maint_menu` (pushes the modal) and
`_run_maint_action` (runs the chosen action) -- they build the id set / action
list differently but dispatch identically. Removed `self.maint_menu`/
`maint_menu_idx`, its registry entry, footer branch, `_key_maint_menu` and
`_overlay_maint_menu`. It too is *absent* from the overlay registry, and the
`pilot.press` harness drives it end-to-end (open, arrow to an action, Enter runs
it; Esc/q/Tab cancel).

**Sixth overlay migrated: the per-worktree action menu (`submenu`) → native
`ModalScreen` (F4).** The `SubMenuScreen(ModalScreen[tuple])` is the last of the
menu overlays. It renders the focused worktree's header (title + meta) and its
state-driven verbs (Open/Resume, Messages, Sync, Cleanup, Finalize, Stop, Jump to
host/caller, plus any contributed actions), tracks the highlight **and the No-mux
toggle** (Space, only while *Open* is focused -- the one in-place mutation among
the menus), and returns the chosen `(action_label, no_mux)` via `dismiss(tuple)`
-- or `dismiss(None)` on cancel; `_open_submenu`'s callback dispatches the verb
(built-in or contributed). Removed `self.submenu`/`submenu_idx`, its registry
entry, footer branch, `_key_submenu`, `_overlay_submenu`, and the now-defunct
`self.submenu = None` reset in `_run_wt_action`. With every menu overlay now
native, the overlay-registry guard's routing proof moved to the still-manual
`cleanup` (scopedlg) overlay. The `pilot.press` harness drives it end-to-end
(open on Enter, Space toggles No-mux, arrow + Enter runs a verb, Esc/q/Tab
cancel).

**Seventh migration -- the Clean/Sync + New-worktree scope dialog (`scopedlg`) →
native `ModalScreen`, and a *redesign* (F4).** The `ScopeDlgScreen(ModalScreen
[bool])` replaces the manual `scopedlg` overlay that both `cleanup` (Clean/Sync)
and `optmenu` (New-worktree options) shared. It renders the option toggles, a
`[Confirm] [Cancel]` button row, and -- for Clean/Sync -- a **read-only impact
list** naming exactly which worktrees the current toggle selection will act on
(the count also rides the Confirm label). The option toggles are mutated in place
on the passed `dlg` dict; the screen returns `dismiss(True|False)` and the opener's
callback runs `_confirm_cleanup(dlg)` / `_confirm_new_worktree(dlg)` on confirm.
This slice is more than a port: the old dialog was a **live filter** that dimmed
the main worktree list in place, docked its toggles at the bottom, and carried a
third focus section for **per-row exclusion** (#2179). That model existed because
the dialog's bucket toggles *were* the scope mechanism; now that scope comes from
the **main-list selection before the dialog opens**, the dialog is a normal
centered modal whose nested impact list is *more* legible (self-contained -- it
advances `visions/picker` §Features/decision-support-before-cost and
consequential-vs-browsing-clarity). Retired with the live-filter model:
`self.cleanup`/`self.optmenu`, `_key_scopedlg`, `_overlay_scopedlg`,
`_enter_cleanup_list`, `_key_cleanup_list`, `_toggle_cleanup_exclude`,
`_cleanup_raw_union`, per-row exclusion (`excluded`), the main-list preview
dimming, the `dock_bottom` render path, and the footer branch; `_cleanup_union`
became `_scope_union(dlg)` (plain bucket union). With `cleanup`/`optmenu` gone the
overlay registry holds only the two remaining live overlays -- `progress` and
`msgview` -- and the overlay-registry guard's routing proof now uses `msgview`.
The `pilot.press` harness drives the modal end-to-end (open, Space toggles a
bucket and the impact list/count narrow live, Tab to Confirm runs the scoped
maintenance progress; Esc cancels).

**Eighth migration -- the live maintenance/profiles progress run (`progress`) →
native `ModalScreen` (F4).** The `ProgressScreen(ModalScreen[None])` replaces the
manual `progress` overlay -- the last *live* one. Unlike the other (static)
migrated overlays it ticks: an `on_mount` interval advances the run (the mock
walker, or a real `MaintenanceExecutor` poll) and repaints, so the background
`_tick` no longer drives it (that would double-step the walker). The run's state
stays on the engine (`self.progress` / `self.executor`) because several entry
points build it -- `_confirm_cleanup` (Clean/Sync), `_run_op_progress` (Stop /
Reclaim / Finalize) and `_start_profiles_run` (Apply) -- and its
state-transition core (`_advance_progress` / `_key_progress`) stays unit-tested
there; each entry point now ends with `_open_progress()`, which
`push_screen`s the `ProgressScreen`. The screen delegates keys to
`_key_progress` (mirroring the old handler exactly -- an unarmed beyond-clean run
shows a confirm gate where Enter proceeds/arms and Esc cancels; a done run closes
on Enter/Esc) and dismisses itself once the engine clears `progress`. With
`progress` gone the overlay registry holds only `msgview`; the overlay-registry
guard's precedence proof (two overlays needed) is skipped while the table is down
to one, and its routing proof still exercises `msgview`. The `pilot.press`
harness drives the modal end-to-end (a gated run's Esc cancels without executing;
an armed run advances to done and Enter closes it).

**Ninth migration -- the recent-messages viewer (`msgview`) → native
`ModalScreen`, and the registry becomes an empty vestige (F4).** The
`MsgViewScreen(ModalScreen[None])` replaces the manual `msgview` overlay -- the
**last** one. Like `ProgressScreen` it is live: the payload loads on a daemon
thread (`_msgview_worker`) that populates the engine-owned `self.msgview` dict
under `_msgview_lock` (a late result for a closed/reopened viewer is dropped by
`rec` identity), and an `on_mount` interval repaints while `loading` -- plus once
more on the loading→loaded transition -- so the result appears without churning a
settled viewer. `_open_msgview` builds the dict, starts the thread, then
`push_screen`s the `MsgViewScreen`; the screen delegates keys to `_key_msgview`
(↑/↓ scroll, Esc/q/Tab/Enter close, mirroring it exactly) and dismisses itself
once the engine clears `msgview`. **With every overlay now native, the manual
overlay registry became empty** -- and a follow-up slice then **retired it**
(next paragraph). The `pilot.press` harness drives the viewer end-to-end (Enter
on *Messages* opens it, the loader thread resolves, Esc closes).

**Tenth slice -- retire the now-empty manual overlay seam (F4 cleanup).** With
all nine overlays native, `_overlay_registry()` returned `[]` and
`_active_overlay()` was always `None` -- pure dead weight. Both methods are now
deleted, along with their three consumers' vestigial branches: `render` drops the
dim/`ov[2]` blit block (Textual's screen stack draws + dims modals above the
widget), `_dispatch_key` drops its `_active_overlay()` route (it only ever runs
for the top-level views now, since a native modal above `PickerScreen` consumes
keys itself), and `on_key`'s binding gate simplifies from
`key in BINDING_KEYS and self._active_overlay() is None` to just
`key in BINDING_KEYS`. The dead manual-panel helpers `_prow` / `_blit_panel`
(used only by the deleted `_overlay_*` renderers) go too. The guard test was
rewritten as `test_manual_overlay_seam_is_retired`: asserts the seam methods no
longer exist and that a nav key drives the main-view selection directly (the F3
keyboard guards already cover binding bubble + overlay swallowing). Behaviour is
unchanged -- the overlay precedence the registry once enforced is now enforced by
Textual's screen stack.

**Global shortcuts are Textual `BINDINGS` (F3).** The truly-global pivot/machine
shortcuts (`ctrl+shift+left/right`, `ctrl+left/right`) are owned by the
framework's binding system, not the manual dispatcher: `PickerScreen.BINDINGS`
maps them to `action_pivot_*` / `action_machine_*`, and `on_key` lets those keys
**bubble** to the binding system (returns without `event.stop()`) -- it now does
so unconditionally, because a native modal on the screen stack consumes keys
itself, so `on_key` only ever runs for the top-level views (the old
`_active_overlay()` guard is gone). Key names are folded through `canonical_key`
(F2) first. A real-framework keyboard harness (`pilot.press`) validates the whole
path end-to-end -- the binding fires the rotation, and is correctly suppressed
while a modal owns the keyboard (Textual's screen stack, not a manual gate).

### Body componentization (F5) -- carving sub-views out of `build_body`

With every dialog native (F4) and the manual overlay seam retired, F5 tackles the
picker *body*. The original F5 framing -- convert the `sel=(zone,index)` +
`stops()` focus model to focusable widgets -- turned out to be a rewrite trap, not
an incremental slice: the picker paints its whole body as **one monolithic
`render()` / `build_body()` Rich-`Text` blob** with `sel == ("ZONE", i)` compared
inline for every tab/button/row (87 engine refs, 121 test couplings, a golden
snapshot). Textual focus is container-level, so the body can't be flipped to
widgets region-by-region -- there's no per-region seam the way F4 had the overlay
registry.

So F5 is **incremental componentization under a moratorium on new
full-screen-at-once renders**: peel cohesive sub-views off the God-object one at a
time, each into a component that owns its own render (and, over successive slices,
its state + focus), until the shared `sel`/`stops` model shrinks to just the
chrome -- at which point converting *that* to widgets is a small, bounded final
step.

**First component -- the Profiles configurator (`ProfilesView`).** The Profiles
pivot body (the host×target grid + its narrow-terminal transposed fallback) is the
most self-contained sub-view (its confirm dialog was already a native
`ProfConfirmScreen`), so it goes first. `PickerScreen.build_body`'s profiles branch
now calls `self.profiles_view.build(add, width, sel)` on a `ProfilesView` component
(instantiated first in `__init__`) instead of the inline `_build_profiles` /
`_build_profiles_transposed` (both deleted). Slice 1 moved the two body-render
*entry* methods behind the component boundary; slice 2 moved every Profiles render
*helper* too (column widths, the visible-column window, host-header / target-label
/ grid-cell visuals, the Apply/Reset button row, the legend); **slice 3 moved the
grid-editing *model* -- the state (`grid` / `applied` / `pcol` / `targets` /
`host_cols` / `_prof_unavailable`) and the pure grid behaviour (`grid_dirty` /
`pending_count` / `cell_locked` / `profiles_present` / `_column_sels` /
`toggle_cell`) -- onto the component.** `PickerScreen` keeps every existing call
site (`setup`, `_dispatch_key`, the Apply/progress plumbing) and the test suite
working via thin **shims**: `@property` pass-throughs for the state fields and
one-line delegating methods for the behaviour (so `self.grid` / `self.pcol` /
`self._toggle_cell()` still resolve, now against `self.profiles_view`). **Slice 4
moved the last piece -- the Apply/load *plumbing*** (`start_load` + the background
per-host column loader, `apply` → the `ProfConfirmScreen` confirm, `_start_run`,
`_make_apply_task`, `commit_applied`, `_target_sel`, and the `_prof_load` /
`_prof_apply` / `_prof_loading` / `_prof_loaded` handles) onto the component. The
apply flow reaches back through `self._eng` only for the genuinely engine-level
*shared* infrastructure it drives -- `mock_mode`, the status line, the screen
stack (`ProfConfirmScreen`), and the maintenance `executor` / `progress` /
`_open_progress` that every maintenance op uses (the same `ProgressScreen`). The
engine keeps thin shims (`_apply_profiles` → `profiles_view.apply()`,
`_prof_*` `@property`s) so `_activate`, `setup`, `_key_progress`'s profiles-commit
branch, and the test suite address them unchanged. **`ProfilesView` is now a fully
self-contained Profiles configurator** -- rendering, grid state, behaviour, and
IO -- ready to become a focusable Textual widget in a later slice. Behaviour is
unchanged -- the same VRows with the same `("PR", i)` / `("BTN", 0)` stops are
emitted; a guard test (`test_profiles_view_component_renders_body`) asserts the
component renders the body, owns the state (`scr.grid is scr.profiles_view.grid`,
`grid` is not a plain engine attribute) and the plumbing (`apply` / `start_load` /
`commit_applied` live on the component; `_prof_load` is not an engine attribute).

**Second component -- the Maintenance pivot body (`MaintenanceView`).** With the
Profiles pattern proven, the Maintenance pivot is carved out next. **Slice 5a moves
the *rendering***: `PickerScreen.build_body`'s maintenance branch now calls
`self.maintenance_view.build(add, width, sel)` on a `MaintenanceView` component
(instantiated in `__init__` right after `profiles_view`) instead of the inline
branch, and the four Maintenance row helpers (`_maint_selectall_row` / `_maint_header`
/ `_maint_group_row` / `_maint_row`) move onto the component as `_selectall_row` /
`_header` / `_group_row` / `_row` (all deleted from `PickerScreen`). One small
enabling change: the `build_body` `add` closure gained an optional `new_section=`
argument so an extracted component can open a grouped section (pinning the section
label + the vrow index the row will occupy) without reaching into the closure's
`cur_section` / `vrows` -- exactly reproducing the inline
`cur_section = (label, len(vrows))` the branch used. **Slice 5b then moves the
selection *model*** -- the state (`maint_sel`) and the grouping / multi-select
*behaviour* (`maint_groups` / `maint_records` / `_maint_ids` / `_toggle_maint` /
`_toggle_maint_all` / `_toggle_group`) -- onto the component. `PickerScreen` keeps a
`maint_sel` `@property` shim (get+set, so `scr.maint_sel = ListSelection(...)` still
resolves) and one-line delegating methods, so its call sites (`_open_maint_menu`,
`_dispatch_key`, `_activate`, the executor poll) and the test suite address them
unchanged. The component reaches back through `self._eng` only for genuinely
engine-level shared infrastructure: the scoped `cleanup_rows` data layer (used by
non-Maintenance code too), the `_checkbox` glyph helper (shared with the Worktrees
multi-select gutter), and the status line (`debug`) -- a clean boundary, Maintenance
selection logic on the component, generic data-scoping + chrome on the engine.
Behaviour is unchanged -- the same VRows with the same `("SA", 0)` / `("GH", gi)` /
`("C", i)` stops and pinned group sections, and the same toggle/select-all/group
semantics; the guard test (`test_maintenance_view_component_renders_body`) asserts
the component renders the body, the inline row helpers are gone from the engine, and
the component owns the selection state (`scr.maint_sel is
scr.maintenance_view.maint_sel`; `maint_sel` is not a plain engine attribute).

**Third component -- the registered-pivot (Tasks) body (`TasksView`).** The
registered/Tasks pivot body is carved out next (#88 F5 slice 6). `build_body`'s
`registered` branch now calls `self.tasks_view.build(add, width, sel)` on a
`TasksView` component (instantiated in `__init__` after `maintenance_view`), and the
two Tasks row helpers (`_task_status_row` for the load/count/empty header line,
`_task_row` for one task entry) move onto the component as `_status_row` / `_row`
(both deleted from `PickerScreen`). Unlike Profiles/Maintenance there is **no
editable state to move**: the registered pivot is read-only, its task list
background-loaded by a `RegisteredPivotRuntime`, and its "selection" is just the
shared `sel` cursor. So the data helpers (`_task_state` / `_task_rows` /
`_task_groups`) and the pivot-scoping context (`_reg_pivot` / `_pivot_machine` /
`_pivot_machine_id` / `_pivot_runtime`) stay on the engine -- they are shared with
`stops` / `region_heads`, the internal-navigation dispatch, and the task action
sub-menu -- and the component reads them via `self._eng`. Group sections are opened
with the same `add(new_section=...)` mechanism. Behaviour is unchanged -- the same
VRows with the same `("T", i)` task stops and pinned worktree-group sections; a guard
test (`test_tasks_view_component_renders_body`) asserts the component renders the
body, the inline row helpers are gone from the engine, and `build_body` routes the
Tasks body through the component with its group sections pinned and the task titles
rendered.

**Fourth (and last) component -- the Worktrees list body (`WorktreesView`).** The
picker's **primary** body -- the machine's worktree list -- is componentized last
(#88 F5 slice 7), once the pattern was proven three times over. `build_body`'s
`worktrees` branch now calls `self.worktrees_view.build(add, width, sel)` on a
`WorktreesView` component (instantiated in `__init__` after `tasks_view`). It's the
largest and most-coupled body: the New-worktree button row, the Active / Recent /
Completed / Unowned section grouping, the multi-select checkbox gutter (glyph shown
only in multi-select mode, the 2-cell gutter always reserved so the table never
shifts), the Clean/Sync focus preview dimming, the layered focus + selection
highlight (green-invert = focused *and* selected, plain invert = focused, grey bg =
selected-but-cursor-moved), and the decorative live worktree-status-core pulse
sub-lines. Like Tasks, this slice moves the **rendering** only: the multi-select
*state* (`wt_sel` / `wt_anchor`) and its range/toggle behaviour stay on the engine
because they thread deeply through the shared key-dispatch + focus machinery
(`_dispatch_key`, `_reconcile_wt_sel`, range-select, focus tracking) -- which is
exactly the `sel`/`stops` chrome the *final* native-focus step addresses -- so the
component reads them (and the list data `current_list` / `list_records`, the
predicates `_wt_multiselect_active` / `_cleanable`, the shared `_checkbox` glyph, and
the chrome rows `tab_bar` / `new_worktree_row` / `active_button`) via `self._eng`.
Behaviour is byte-for-byte unchanged -- the golden snapshot
`worktree-manager/tests/production_picker/goldens/picker/worktrees_list.txt`
matches without modification, and a guard
test (`test_worktrees_view_component_renders_body`) asserts the component renders the
body with the `("BTN", 0)` button row + one `("L", i)` stop per worktree and pinned
group sections.

**Body componentization complete (slices 1-7).** All four pivot bodies are now
self-contained components -- `ProfilesView` (fully: render + state + behaviour + IO),
`MaintenanceView` (render + selection state/behaviour), `TasksView` (render;
read-only, no state), and `WorktreesView` (render; multi-select state kept on the
engine). `build_body` is now just its `add` scaffold plus a four-way `_kind()`
dispatch to `self.<view>.build(add, width, sel)` -- the monolithic
render-everything-at-once blob is gone, and the moratorium held. What remains on the
shared `sel`/`stops` model is the **chrome** (the top pivot tabs / machine row /
button row) and the multi-select state that rides the key-dispatch machinery. Turning
*that* residue into native Textual focus -- making each `build` a focusable widget --
is the small final step, and may still be deferred as a judgement call per the
vision's stability bias.

### Native focus (NF) -- leveraging the framework's focus system

With the overlays native (F4) and the bodies componentized (F5), the picker's
last hand-rolled subsystem is **focus itself**: `PickerApp` composes a single
`PickerScreen(Widget)` that blits the whole screen in one `render()` and drives
focus manually (`sel=(zone,index)` + `stops()` + `on_key` -> `_dispatch_key`).
NF migrates that toward Textual's **native focus** -- real focusable widgets the
framework moves focus between and styles (`:focus`) -- rather than an immediate-mode
monolith. This is the deliberate application of a standing goal: *leverage the
native capabilities of the chosen framework* instead of reimplementing them. Like
F4/F5 it is a **sequence of independently-shippable, behaviour-preserving slices**,
never a big-bang; the main-screen `sel`/`stops` model (87 engine refs, ~93 test
couplings, the capture/golden pipeline) is migrated last, incrementally.

**NF1 -- native focus *inside* the modals (the beachhead).** The F4
`ModalScreen`s made the *overlays* native, but each still navigated its own
**internals** by hand: a `self.idx` cursor, an `on_key` if/elif, and a re-rendered
static `Panel`. NF1 replaces those internals with real focusable Textual widgets --
the natural first slice, fully isolated from the main-screen focus model. **First
slice:** the two simple index-menu modals, `CfgMenuScreen` (⚙ Configuration) and
`MaintMenuScreen` (Maintenance actions), now compose a native
[`OptionList`](https://textual.textualize.io/widgets/option_list/): the framework
owns focus, up/down movement, and Enter-to-select, and the menu returns its choice
via `on_option_list_option_selected` -> `dismiss(event.option_index)`. The manual
`idx`/`on_key`/`_panel`/`_refresh` are gone; the title/hint ride the widget border
(Cfg) or a description pane that tracks the highlighted action via
`on_option_list_option_highlighted` (Maint); Esc/q cancel through `BINDINGS`
actions. Modest, cleaner look; behaviour-preserving -- every existing menu test
(which drives `pilot.press("down"/"enter")` and reads `menu._items`/`_actions`)
passes unchanged, and a guard test (`test_index_menus_use_native_optionlist`)
asserts each modal composes a focused `OptionList` whose option count mirrors the
menu items. Later NF1 slices give the remaining modals (the confirms -> `Button`s,
the other menus -> `OptionList`) the same treatment; NF2+ then tackle the main
screen (compose skeleton -> chrome widgets -> body list widgets -> retire
`sel`/`stops`).

**NF1 slice 2 -- `TaskMenuScreen` -> native `OptionList`.** The registered-pivot
task action sub-menu gets the same single-select treatment as Cfg/Maint: a native
`OptionList` (framework-owned focus + up/down + Enter) below a task-title/subtitle
header and above a description pane that tracks the highlighted action via
`OptionHighlighted`; `dismiss(event.option_index)` returns the choice, Esc/q cancel
via `BINDINGS`. The hand-rolled `idx`/`on_key`/`_panel`/`_refresh` are gone.
Behaviour-preserving (the real-pipeline task-menu tests drive `pilot.press` and read
`menu._actions` unchanged; the test now also asserts the composed `OptionList` is
focused).

**A guiding rule for the rest of NF (the tab-group principle).** Each interactive
*group* becomes **one** native container widget = **one tab-stop**, with the arrow
keys moving *within* it -- never one tab-stop per item. Textual's list widgets are
each a tab-group by construction: `OptionList` (single-select menus), `SelectionList`
(multi-select **checkbox lists** -- the New-worktree options `Anchor repo`/`No Mux`/`AHP`/`Local
model` and the Clean/Sync scope buckets, both hand-rolled in `ScopeDlgScreen`
today), and `RadioSet` (pick-exactly-one). Only a *heterogeneous* group the native
lists don't cover (a `Confirm`/`Cancel` button pair; later, the main-screen chrome)
needs a small reusable **`FocusGroup`** primitive -- a focusable container whose
children are not individually focusable, arrow moves an internal highlight, Enter
activates -- added when the first such case lands, not speculatively.

**NF1 addendum -- modal A/B capture + palette consistency.** Native widgets adopt
Textual's default theme tokens unless told otherwise, and the first ones did:
`OptionList`'s default `background` is `$panel` (a bluer grey than the picker's
`$surface` base) and its cursor uses `$primary` (blue) -- so the converted menus
read as "dark blue", inconsistent with the rest of the picker. Fixed by pinning the
modal widgets to the picker palette: `background: $surface` (matching the main
screen behind the scrim) and an orange highlight
(`.option-list--option-highlighted { background: #ffaf00; color: black }`, echoing
`C_BTN_SEL`). To *catch* this class of regression -- and to A/B a modal's look
across the migration -- two things landed: (1) a `capture.capture_modal(source,
opener)` seam that exports the **composited app** (picker + the open `ModalScreen`)
as an SVG via Textual's app-level screenshot, since a native modal lives on the
screen stack and is invisible to the `PickerScreen.render()` capture seams (this
also advances vision item A -- modals become auditable/shareable); and (2) an
automated guard asserting each native modal's list `background` resolves to the same
`Color` as the base picker screen (i.e. `$surface`, not the bluer `$panel`). The
before/after for any slice is a `capture_modal` at `HEAD` vs the pre-NF commit --
Git is the "fork", so no old-vs-new component duplication is kept in the tree.

**NF1 addendum 2 -- native-widget polish to match the picker's craft.** An A/B
screenshot pass (rasterized from `capture_modal` SVGs) surfaced two more
regressions the palette fix alone didn't cover: the native menus were vertically
*cramped* (no breathing room) and used a *loud* full-width solid-orange selection
bar, versus the old menus' subtle grey. Fixed by adopting the picker's own idiom:
the highlighted option uses `text-style: bold reverse` (a subtle reverse bar, like
the worktree list's focused row) rather than a saturated block, `padding: 1 2`
restores the breathing room, and the key-hint moved from an orange
`border_subtitle` to a **muted-grey line inside** the frame (so `CfgMenuScreen` now
shares the framed `Vertical` + inside-hint shape of `Maint`/`Task`). Net: the native
`OptionList` menus now read like the hand-drawn `Panel`s they replaced -- same
craft, native focus. (The A/B rasterizer detail that bit twice: Rich lays out the
SVG by placing every glyph at an x-position computed from **Fira Code**'s metrics
and names it via a CDN `@font-face`. An offline rasterizer must supply the *actual*
Fira Code font file -- substituting another monospace (e.g. Consolas) renders the
text but leaves the **box-drawing borders choppy**, because its glyph advance
doesn't match Rich's cell grid; and letting it fall back to a proportional serif
misrepresents the layout entirely. The picker and the `capture` SVG are unaffected
either way -- a real terminal always paints on its own cell grid. This flow is
codified as a reusable tool -- `scripts/picker-snapshot/` (capture -> SVG ->
`svg2png.mjs` with Fira Code @ 3x) -- so demos/A-B renders are reproducible and the
choppy-substitute mistake isn't re-derivable.)

**NF1 addendum 3 -- prominent focus highlight (operator soak feedback).**
Addendum 2's move to a *subtle* `text-style: bold reverse` bar was the wrong call:
an operator soak of the toggle-ON picker found the focused option in the action
dialogs *too subtle to read at a glance* -- and `TaskMenuScreen` (slice 2) had never
actually adopted the reverse idiom, so the modals were already inconsistent (amber in
Task, faint-reverse everywhere else). Reversed here: every native menu's focused
option now uses the **prominent amber bar** (`.option-list--option-highlighted {
background: #ffaf00; color: black; text-style: bold }`, echoing `C_BTN_SEL` and the
`+ New worktree...` accent), standardized across `SubMenuScreen`, `CfgMenuScreen`,
`MaintMenuScreen`, and `ScopeDlgScreen` to match `TaskMenuScreen`. For
`ScopeDlgScreen`'s `SelectionList`, the checkbox-gutter highlighted states
(`selection-list--button-highlighted` / `--button-selected-highlighted`) are pinned
to the same amber so the highlighted row renders as a single uniform bar rather than
a surface-coloured patch inside the amber. Advances `visions/picker` Behaviors
(keyboard-first -- "focus always visually clear"); A/B-confirmed via `capture_modal`
before/after on `submenu`/`cfg`/`maint`/`clean`. The subtle-vs-loud tension is a
genuine judgement call; live operator feedback on real data is the tie-breaker.

**NF1 slice 3 -- the checkbox dialogs -> `SelectionList` + the `FocusGroup`
primitive.** `ScopeDlgScreen` (shared by Clean/Sync scope and the New-worktree
options `Anchor repo`/`No Mux`/`AHP`/`Local model`) was the picker's genuine
**multi-select checkbox list**, hand-rolled as a `section`/`idx`/`bidx` cursor over
a static `Panel`. It now composes a native Textual **`SelectionList`** for the
toggles (one tab-stop; arrow to move, Space to toggle -- the framework owns focus +
checkbox state) plus the migration's first reusable **`FocusGroup`** for the
`[Confirm] [Cancel]` row. `FocusGroup` is the native answer to the *tab-group*
requirement: a single focusable tab-stop whose children are **not** individually
focusable -- arrow moves an internal highlight, Enter/Space activates (posting a
`FocusGroup.Activated` message) -- for the heterogeneous rows the list widgets
don't cover. Tab moves between the two, giving the old two-section model natively.
The `dlg["opts"][i]["on"]` toggles are mirrored back from the `SelectionList`
selection on every `SelectedChanged`, so `_union()`, the live impact list, and the
callers (`_confirm_new_worktree` / `_confirm_cleanup`) read the confirmed selection
unchanged. A guard (`test_scope_dialog_uses_native_selectionlist_and_focusgroup`)
asserts the native widgets + palette; the two tests that drove the old
`section`/`idx` model were updated to the native flow (Tab between widgets, focus
assertions).

Three `FocusGroup`/`SelectionList` implementation gotchas the A/B render caught that
the unit tests did **not** (all four are invisible to behaviour tests -- the value
of the `capture_modal` A/B habit): (1) a bare `Widget.render()` returning a `Text`
has **no content-width measurement**, so Textual clips the row to a few columns and
the second button vanished -- fixed by composing a child `Static` (which measures
its content); (2) `height: 1` on the `FocusGroup` clipped that child (it laid out
one row *below* the parent's single-row region) -- fixed with `height: auto` so it
sizes to the child; (3) `has_focus` on the container read unreliably at
screenshot time, so the focused button lost its highlight -- fixed with an explicit
`_focused` flag toggled in `on_focus`/`on_blur`; and (4) `SelectionList`'s checkbox
inherits Textual's `$panel`/`$primary` (blue) tokens -- repinned via the
`selection-list--button*` component classes to a dim grey for unchecked and green
for checked (the picker's ☐/☑ idiom), on `$surface`. Same `$surface` +
reverse-highlight + framed-layout craft as the menu slices.

**NF1 slice 4 -- `SubMenuScreen` (the per-worktree action menu) -> native
`OptionList` + a native `Checkbox` for No-mux.** The trickiest NF1 modal: a
single-select verb menu (Open/Resume, Messages, Sync, Cleanup, Finalize, Stop,
Reclaim, Jump to host/caller, plus contributed actions) *and* a boolean modifier
(No-mux) that previously rode on the Open verb -- a hand-rolled `idx` + `on_key`
over a static `Panel`, where **Space toggled No-mux only while Open was
highlighted** and the label mutated to "Open · no-mux". It now composes a native
Textual **`OptionList`** for the verbs (the framework owns focus, up/down, and
Enter-to-select; a description pane tracks the highlight via `OptionHighlighted`)
inside the same orange-framed `Vertical` as the other menus, above a description
pane, with the header (title + meta + session id) on top. Per an explicit operator
steer -- *"remove any specific keyboarding requirement for no-mux"* -- No-mux
became a native toggle control. Its **first** form was a separate `Checkbox`,
which shipped a usability bug: the checkbox was only reachable by **Tab**, and the
operator (naturally arrow-driving the menu) could not reach it. The **fix** folds
No-mux into the OptionList itself as an arrow-reachable **toggle row** at the
bottom of the verb list (`☐ No Mux` / `☑ No Mux`, shown only when *Open* is
offered, since it modifies only Open): ↓ onto the row, Enter or Space flips it and
stays open; Enter on a verb dismisses with `(verb, no_mux)`. No Tab, no separate
widget -- pure arrow navigation. `no_mux` is plain screen state (`_no_mux`), the
toggle row's prompt is swapped via `replace_option_prompt_at_index`, and a
`space` screen binding toggles it only while that row is highlighted (a stray
Space on a verb is inert). `dismiss((verb, no_mux))` and every caller (`_after`,
`_resume_decision`) are unchanged; `_open_submenu` and the ~20 tests reading
`menu._actions` / `menu.no_mux` still hold (the toggle test drives ↓ + Space, no
Tab). The glyph uses the picker's dim-grey (unchecked) / green (checked) idiom,
matching the `SelectionList` treatment.


A palette gotcha this slice surfaced (caught by the A/B render, invisible to the
all-green behaviour tests): Textual's `OptionList` applies `&:focus {
background-tint: $foreground 5% }` to the *whole* focused list, and its
`OptionList:focus > .option-list--option-highlighted` rule (higher specificity than
a plain `.option-list--option-highlighted` override) repaints the highlighted row
with `$block-cursor-background`. Net effect on a multi-option focused menu: the
selected row looked **recessed** while the *non*-selected rows carried a distracting
grey band -- an inverted focus affordance. Fixed by (a) neutralising the tint with
`OptionList:focus { background-tint: $surface 0% }` and (b) adding the `:focus >
.option-list--option-highlighted` variant to the highlight override so the picker's
reverse-bar wins. The same two lines were applied to `CfgMenuScreen`,
`MaintMenuScreen`, and `TaskMenuScreen` (identical idiom, same Textual default) so
every native menu renders its focused option consistently whenever it lists 2+
options. `render.py` gained `--modal submenu` (and `--modal maint`) openers for the
standing A/B habit.

**NF1 slice 5 -- the confirm modals (`QuitConfirmScreen` / `ProfConfirmScreen`) ->
the `FocusGroup` primitive.** The two remaining hand-rolled modals -- both an
`idx` + `on_key` (Quit) / `on_key` (Prof) over a static `Panel` -- convert their
button rows to the reusable `FocusGroup` introduced in slice 3. `QuitConfirmScreen`
composes the prompt + a `[Quit] [Stay]` FocusGroup (`initial=1`, so *Stay* is the
safe default a reflexive Enter can't override) + a muted key-hint, all in the
orange-framed `Vertical`; y / n / Esc / q remain screen `BINDINGS` so they fire
regardless of child focus. `ProfConfirmScreen` keeps its verbatim add/remove diff
body (now a `Static` via `_diff_body()`) and destructive-change warning, and swaps
its Apply/Cancel row for a `[Apply] [Cancel]` FocusGroup (`initial=0`); Esc/q cancel
via `BINDINGS`. Both return their verdict from `on_focus_group_activated` ->
`dismiss(bool)`; `_cf`/`_host_cols` and every caller/test contract are unchanged
(`test_escape_on_main_view_confirms_before_quit`, the profiles-apply confirm/cancel
tests). That completes NF1 -- **all nine picker modals now navigate via native
Textual widgets** (`OptionList` single-select, `SelectionList` multi-select,
`FocusGroup` heterogeneous rows), one tab-stop per group, arrow-within, no
hand-rolled `idx`/`on_key`/`_panel`.

Two gotchas this slice surfaced (both caught by the A/B render, invisible to the
green tests): (1) a `FocusGroup` composes its own child `Static`, so at *screen*
`on_mount` the grandchild may not be mounted yet and `query_one("#…buttons",
FocusGroup).focus()` raised `NoMatches` -- fixed by deferring the focus with
`call_after_refresh` (ScopeDlg dodged this only because its default path focuses the
`SelectionList`, not the FocusGroup); (2) a `width: auto` framed `Vertical` with a
border collapsed to an empty box -- the confirm frames need a **fixed** width like
every other menu (`QuitConfirmScreen` -> `width: 48`; `ProfConfirmScreen` keeps
`width: 72`). `render.py` gained `--modal quit` and `--modal prof` openers (the
latter pushes the confirm directly with a synthetic add/remove diff, avoiding the
whole profiles-grid drive).

#### NF2 -- the main-screen compose skeleton

With NF1 done (every modal native), NF2 begins migrating the **main screen** off
its single `render()` leaf toward a Textual container composing child leaf
widgets. This is the highest-risk stretch: 93 tests `query_one(PickerScreen)` and
drive its manual `sel`/`on_key` model, the `capture` module and the golden
(`worktree-manager/tests/production_picker/goldens/picker/worktrees_list.txt`)
ride `render()`, so the monolith is
retired **last**, incrementally, keeping the golden byte-identical at every step.

**NF2 slice 1 -- the segment seam + the `AGENT_WORKTREES_PICKER_NF` live toggle.**
`render()` was refactored to build its output from a single
`_frame_segments()` producing the four screen segments -- **header** (title +
htabs), **chrome** (scroll-border + stats), **body** (the windowed
`build_body` rows), **footer** (scroll-border + footer line) -- as lists of `Text`
rows, which `render()` flattens in order via a shared `_join_lines()`. This is a
pure refactor: the monolith output is byte-identical (golden unchanged). Behind the
`AGENT_WORKTREES_PICKER_NF` env toggle (default OFF), `PickerScreen.compose()` now
yields four leaf `_PickerSegment` widgets (`#nf-header/#nf-chrome/#nf-body/#nf-footer`,
laid out `height: 2 / 2 / 1fr / 2`), each rendering its named slice of
`_frame_segments()`. Because the body's `body_h` derives from the screen height
(`H - len(header) - 4`) and the body widget's `1fr` slot resolves to the same
`H - 6`, the composed tree is pixel-identical to the monolith -- verified by a live
`export_screenshot` and by `test_nf_compose_skeleton_mounts_identical_segments`,
which asserts each segment's `render()` equals its slice and that the flattened
segments equal the whole-screen `render()`.

The toggle is **default OFF**, so `compose()` yields nothing -> `PickerScreen` stays
a render-leaf and `render()`, the `capture` seams, the golden, and all 93 couplings
are untouched (`test_nf_compose_skeleton_disabled_by_default`). A `refresh()`
override propagates state changes to the segment widgets when the skeleton is live
(a no-op when disabled). The segments are **not focusable** -- NF2 is the *visual*
compose skeleton only; region/row focus stays on the manual model until NF3/NF4
migrate the chrome regions and body rows to real focusable widgets, and NF5 retires
`sel`/`stops`/`_dispatch_key`.

**NF3 slice 1 -- chrome region decomposition (header -> title + pivots).** NF3's
job is to turn the chrome regions into real focusable widgets with native Tab
between them. Its first step is *decomposition*: the chrome regions (pivot tabs,
machine scope, buttons) are `sel`-coupled and rendered across `topbar()` and
`build_body()`, so they don't map 1:1 to NF2's four segments -- making them
focusable together needs each region to be its own widget first. This slice splits
the **header** segment into its two conceptual region rows: `#nf-title` (the
identity row -- "Worktree Manager", version, update indicator, host) and `#nf-pivots`
(the WORKTREES/Tasks/Bridges pivot tabs + the ⚙ Configuration entry). `_PickerSegment`
gained an optional `rows` slice so one segment can back several row-widgets; the two
render header rows `0:1` and `1:2` and recompose the whole header byte-identically
(`test_nf_compose_skeleton_mounts_identical_segments`). Still toggle-gated, still
non-focusable -- the pivots are now their *own* region widget, the granularity the
focusable-chrome slices (extracting the machine-scope + button regions from
`build_body`, then wiring native Tab across all chrome regions) build on next.

**NF3 slice 2 -- untangling the body's chrome from its data (source split).**
The machine-scope (`M`) and button (`BTN`) regions are emitted *interleaved* with
the scrolling data inside each pivot's view component (`WorktreesView.build`,
`MaintenanceView.build`, `TasksView.build`), which is exactly what blocks rendering
them as separate fixed/focusable widgets. This slice untangles that at the source:
each view's `build()` splits into `build_chrome()` (the leading machine-scope row +
top New/Clean/Sync button region) and `build_data()` (the column header + the
scrolling section/row list), with `build()` emitting both in order so the
monolithic `build_body()` -- and thus `render()` and the golden -- are byte-identical
(`ProfilesView`, which lives under Configuration with its own host-column axes and
no top chrome, gets a no-op `build_chrome` for a uniform interface). A new
`PickerScreen._build_body_split(width)` drives the two emitters into separate VRow
sinks and returns `(chrome_vrows, data_vrows)`; `test_build_body_split_recomposes_monolith`
asserts, for **every** pivot, that the concatenated rows equal `build_body()`
byte-for-byte. Nothing in the live render path changes yet -- this is the pure
decomposition the next slice needs to render the chrome fixed (and focusable) while
only the data scrolls. The monolith stays authoritative; the split is consumed by
the compose tree (behind the toggle) in the following slice.

**NF3 slice 3 -- the compose tree renders the chrome fixed, scrolls only the
data.** The slice-2 split is now wired into the compose tree: the single
`#nf-body` widget is replaced by `#nf-body-chrome` (a `_PickerBodyChrome`,
`height: auto`, rendering the fixed machine-scope + button rows) above
`#nf-body-data` (a `_PickerBodyData`, `height: 1fr`, windowing only the data
rows). The data widget scrolls independently via a data-relative offset
`_data_top` (distinct from the monolith's `top`): `_ensure_data_visible` scrolls
it to keep the selected data row in view, `_data_sticky` pins the current section
header, and `_data_lines` windows + pads to the widget's own height. Because the
body's height budget is the same either way, the composed chrome (N rows) + data
(`body_h - N` rows) is **byte-identical to the monolith at the top of an unscrolled
list** (`test_nf_compose_skeleton_mounts_identical_segments`, comparing chrome +
data against `frame["body"]`). When the list is long enough to scroll, the two
paths *intentionally* diverge: the monolith scrolls the chrome off with the data,
while the compose tree keeps the machine-scope + New/Clean/Sync buttons **fixed**
and scrolls only the rows beneath them (verified by a live `export_screenshot` --
chrome pinned, `— Recent` section header sticky, scroll arrows lit). That
divergence is the NF end-state and is fully contained to the opt-in toggle: with
`AGENT_WORKTREES_PICKER_NF` unset, `render()` and the golden are untouched. The two
body widgets are still `can_focus = False` -- the fixed chrome they establish is
what the focusable-region wiring (native Tab across machine-scope / buttons, `sel`
sync) lands on next.

**NF3 slice 4 -- the chrome + data regions become focusable widgets (the focus
bridge).** With the fixed-chrome layout in place, the region views become real
focusable widgets: `_PickerPivots` (zone `V`), `_PickerMachine` (`M`),
`_PickerButtons` (`BTN`), and `_PickerBodyData` (the data region), all subclassing
`_FocusRegion`. The body's `#nf-body-chrome` splits into `#nf-machine` +
`#nf-buttons` (via `_chrome_split`, at the button row) so the machine-scope and
button regions are independently focusable. `_FocusRegion` is the **bridge** that
lets native Tab move between regions while the manual dispatcher still owns
navigation (retired only at NF5):

* `on_focus` -> point `sel` at this region's head (unless it already sits here);
* `on_key` -> forward every key to `_dispatch_key` (mirroring `PickerScreen.on_key`
  exactly, incl. letting the global pivot/machine `BINDINGS` bubble and the `[`/`]`
  character shortcut), then `_sync_focus_to_sel` mirrors native focus back onto the
  region `sel` now names, and repaint. Consuming the key suppresses Textual's own
  Tab so region movement runs through `region_heads` unchanged.

`_sync_focus_to_sel` maps `sel[0]` -> region widget (`_ZONE_WIDGET`), and on mount
`_nf_initial_focus` places focus on the default `sel`'s region (guarded by
`_nf_mounted` so the framework's mount-time auto-focus can't stomp the default sel).
Net effect (verified live and by `test_nf_focus_bridge_tab_moves_between_regions`):
Tab cycles pivots -> machine -> buttons -> data and back, the focused region
carries the picker's own `sel`-driven highlight, and the footer hint tracks it --
all still contained to the `AGENT_WORKTREES_PICKER_NF` toggle (default OFF =
untouched monolith). NF5 will invert the bridge (native focus becomes the source of
truth and `sel`/`stops`/`_dispatch_key` retire), and NF4 makes the data rows
individually focusable within `_PickerBodyData`.

**NF4 (in progress) -- pointer parity for the focusable regions.** The first NF4
step leverages a native capability the hand-rolled `sel` model never had: the
mouse. `_FocusRegion.on_click` focuses the clicked region (Textual focuses a
focusable widget on press; `on_focus` then points `sel` at the region head).
`_PickerBodyData` overrides `on_click` to address a finer target -- it maps the
click's row offset onto the drawn window (`_data_stop_at`, which shares
`_data_window` with the renderer so a click hits exactly the row that was drawn)
and, when it lands on a real data row, points `sel` there and lets single-select
track focus (`_wt_track_focus`); a **double-click** activates the row (opens its
action -- the submenu for a worktree -- the pointer parallel to Enter). Scroll-wheel
over the data body moves the selection (`on_mouse_scroll_down`/`up` ->
`_dispatch_key`). Verified by `test_nf_pointer_click_selects_data_row` and
`test_nf_pointer_double_click_opens_row`. Still toggle-gated; the full native list
widget (rows as individual native options) and NF5's retirement of the manual model
remain.

**NF5 (the cutover, in progress) -- native the default.** NF5 makes the compose/
native path the shipping default and retires the byte-identical `render()` fallback.
A structural fact shapes it: the manual `sel`/`stops`/`_dispatch_key` navigation
model is **shared** by both toggle states (OFF `render()` and ON `compose()` both
read `sel` and route keys through `_dispatch_key`) -- it is *not* toggle-gated. So
"inverting the bridge / retiring `sel`" is entangled with the default-flip; there is
no byte-identical-safe way to invert a shared model. The chosen path (Strategy A) is
a **pragmatic cutover**: flip the default, keep `sel`/`stops`/`_dispatch_key` as the
*internal* nav model the native widgets drive (so the ~100 `sel`/`stops`-reading
tests keep passing -- no mass rewrite), retire the env toggle + `render()` *display*
fallback (keeping `render()` as the deterministic *capture* seam), then let native
widgets own keys and migrate tests as low-risk follow-up cleanup.

**NF5 slice 1 -- parity-harden the toggle-ON path.** Before flipping, the whole
suite was run with `AGENT_WORKTREES_PICKER_NF=1` forced on -- simulating the
post-flip world. The result was near-total parity: the only real gap was the
Maintenance pivot, where the "~N MiB" size counter (`status_text` -> `_size_mb`)
crashed on the test fixtures' **non-hex ids** (`_size_mb` did `int(id4, 16)`). The
compose/segment path renders that counter eagerly (on any id, during mount/refresh),
where the monolith tests had wrapped their `build_body` calls in a `_size_mb`-
neutralizing monkeypatch. Fixed by hardening `_size_mb` to fall back to a char-sum
for any non-hex id (the hex path -- real/demo worktree suffixes -- stays
byte-identical). Guarded by `test_size_mb_handles_non_hex_id` (unit) and
`test_nf_maintenance_pivot_renders_under_toggle` (end-to-end under the toggle). With
that fix, forced-ON is fully green except `test_nf_compose_skeleton_disabled_by_default`
(which asserts OFF-is-default and is rewritten by the flip itself).

**NF5 slice 2 -- flip the default to native.** `_nf_compose_enabled()` now defaults
**ON**: with `AGENT_WORKTREES_PICKER_NF` unset, `PickerScreen` composes its segment/
region widgets and native focus drives the picker. Setting the var to a falsey value
(`0`/`false`/`no`/`off`) forces the legacy monolithic `render()` path -- a temporary
**rollback escape hatch** kept until NF5-3 retires the monolith (mirroring the
picker's own `AGENT_WORKTREES_LEGACY_PICKER` rollback switch). Because "env unset ->
ON" is behaviourally identical to the forced-ON parity run from slice 1, the flip
lands exactly that validated world: the full suite is green in the default (now ON)
mode (1674 passed), and the opt-out (`=0`) still drives the golden/monolith path
green. `test_nf_compose_skeleton_disabled_by_default` is replaced by
`test_nf_compose_default_on_with_opt_out`, which asserts the default composes the
widget tree and each falsey opt-out value forces the render-leaf. The `sel`/`stops`/
`_dispatch_key` model remains as the internal navigation the native widgets drive, so
the ~100 `sel`/`stops`-reading tests keep passing unchanged.

**NF5 slice 3 -- retire the toggle; `render()` becomes the capture seam.** The env
toggle and the OFF fallback are removed: `_nf_compose_enabled()` is gone,
`PickerScreen._nf_enabled` is gone, `compose()` unconditionally yields the segment/
region tree, and the `on_mount` / `_refresh_nf_segments` / `_sync_focus_to_sel`
guards are dropped. **`render()` is deliberately NOT deleted** -- it is not dead
code. It is the picker's *deterministic reference renderer*, on which the whole
capture/audit stack rides: `capture.py`'s `screen_to_text` / `_ansi` / `_svg` -- and
thus the golden tests, the `picker-snapshot` A/B tool, and the picker vision's
`Features/auditable-testable-rendering` + `Behaviors/renderable-and-assertable-headless`
-- all call `scr.render()`. Deleting it would break capture and regress a stated
vision behaviour. So `render()` is *reframed*, not removed: no longer the **display**
path (the composed widgets are), but retained as the **capture** path. Display and
capture both derive from `_frame_segments` / `_build_body_split`, so they cannot
drift, and the golden still meaningfully guards that shared source. The `=0` opt-out
test is replaced by `test_nf_compose_is_the_sole_path` (the tree always composes; the
`_nf_enabled` attribute is gone). Full suite green (1674 passed). Next: **NF5-4**
migrates capture off `render()` so the monolith can be deleted for real.

**NF5 slice 4 -- capture from the compositor; delete `render()`.** Slice 3 kept
`render()` because the capture/audit stack rode on it. Slice 4 removes that last
dependency: capture now sources the character grid from **Textual's live compositor**
(the composed segment/region widget tree that actually paints), not a parallel
whole-screen render. `capture.py` reads `scr.screen._compositor.render_strips()`,
flattens the per-row strips into one newline-separated `Segment` stream, and feeds it
to the *same* recording Rich `Console` as before -- so `text` / `ansi` / `svg` are
byte-identical to the former `render()`-based seam (verified: ansi + svg identical,
text differs only in blank-line trailing spaces that the golden's `_normalize`
rstrips), and the `picker-snapshot` A/B tool is unaffected. Capturing what is
*actually displayed* is also strictly more correct than a second renderer. With
capture off `render()`, the last direct callers were six test sites (`str(scr.render())`
/ `scr.render().plain` text dumps); those move to `capture.screen_to_text(scr)`, and
**`PickerScreen.render()` is deleted**. The base `Widget.render()` blank layer sits
harmlessly behind the children (which fill the screen), so the display is unchanged --
proven by the golden staying byte-identical. `_frame_segments` / `_join_lines` /
`_build_body_split` remain (the composed widgets derive from them). Full suite green
(1686 passed). This completes the NF cutover: the native compose tree is the sole
display path *and* the sole render path; the monolith is gone; the picker vision's
auditable-rendering is preserved (now sourced from the real display). What remains is
purely optional: excising the internal `sel`/`stops`/`_dispatch_key` model (which
still works fine as the widgets' navigation backing) and migrating its ~100 tests --
deferred as low-value churn under Strategy A.

**NF5-5 -- swappable native `OptionList` data body (in progress, opt-in).** The
operator's call for the "native furniture": the composed widgets gave native focus/
Tab/click/scroll/modals, but the data body still *painted styled text lines* and
tracked the manual `sel` cursor. NF5-5 replaces it with a genuine native
`OptionList` -- built the same swap-behind-a-toggle way NF1-NF5 were, so it can be
soaked before it becomes the default.

- **Historical toggle.** During the soak this shipped behind an opt-in
  environment toggle, swapping `_PickerNativeData` (an `OptionList` subclass)
  in place of the text-line `_PickerBodyData` for the `nf-body-data` region.
- **Options from the same rows.** `_PickerNativeData` builds its options from a new
  `_build_data_vrows(width, sel)` (data-only -- it renders no chrome, so it never
  drives `build_chrome`/`tab_bar` before `setup()`), passing a *sentinel* sel so the
  focus-cursor highlight is **not** baked into the row text (the native widget owns
  the cursor via `.option-list--option-highlighted`, styled amber to match the
  modals). `wt_sel` background + dimming stay baked. Non-selectable rows (column
  header, section headers, live-pulse sublines) become **disabled** options -- the
  native cursor skips them, exactly as the manual `stops` did.
- **Bridged to `sel` both ways.** `OptionHighlighted` mirrors the native cursor into
  `sel`; external `sel` changes mirror onto `.highlighted`. Options rebuild only when
  a coarse data **signature** changes (kind/machine/records/`wt_sel`/pulse), so plain
  cursor moves stay smooth and native. `on_key` lets `OptionList` own up/down/enter/
  home/end/page and routes everything else (Tab region cycle, `[`/`]`, machine/pivot
  shortcuts) through the manual model, so region navigation is unchanged. Enter/click
  -> `_activate()`.
- **Slice 1 status.** Mounts, renders every pivot's rows as native options, Tab in/
  out works, native up/down navigate and mirror into `sel`; validated by
  `test_native_list_body_mounts_and_navigates` (+ `_disabled_by_default`), full suite
  green (1690), A/B render clean. Known rough edges for the soak (later slices):
  section headers render as plain disabled rows (no sticky-pin yet), the multi-select
  gutter + shift-range and the live-pulse sublines are baked-text best-effort (not yet
  native), single-click activates (native `OptionList` select) rather than select-then-
  double-click, and up from the top row doesn't cross into chrome (Tab does). Once
  soaked, later slices port sections/multiselect/pulse and flip the default.

**NF5-5 slice 2 -- byte-identical grid parity + width fix.** A parity pass
captured the home screen in both implementations and asserted the normalized
character grids were **identical** -- and equal to the golden. It surfaced one real bug: the native
options were first built at the `size.width or 100` *fallback* (the screen wasn't
sized yet) and never rebuilt at the real width, so the full-width section rules were
100 cols vs 118. Fixed by adding `size.width` to the rebuild **signature** and
rebuilding `on_resize`. With that, native-ON and text-line-OFF render byte-for-byte
the same grid (the cursor style differs -- amber vs reverse -- but that is style, not
characters). The parity harness is the operator's requested guard: every later
native-list slice re-runs it, so the swap stays a true drop-in. Multi-select
(Space toggle, Shift+Down range) and activation (Enter -> submenu) work under the
native list unchanged -- they route through the manual model via `on_key`, and the
gutter renders in byte-identical parity (`test_native_list_multiselect_and_activation`,
`test_native_list_multiselect_grid_parity`). Parity holds across pivots -- the
Maintenance pivot (group sections + select-all) is byte-identical too
(`test_native_list_maintenance_grid_parity`). The scrolled-state divergence --
the text-line body pins the current **section header** at the top and a native
`OptionList` scrolls it away -- is **resolved** by `_PickerStickyHeader`: a 1-row
widget above the list (`display: none` until scrolled) that pins the current
section's header while its own row is off-screen, tracked from the OptionList's
`scroll_offset` on refresh/highlight (`test_native_list_sticky_header`). It is
hidden at the top, so the unscrolled grid parity is unchanged. The other deliberate
native behaviours to weigh at the flip: single-click **activates**
(native select) vs the text body's select-then-double-click, and arrow-up from the
top data row stays in the list (Tab reaches the chrome) rather than crossing up. Per-row **checkboxes are now always shown** (`WorktreesView.build_data` no longer hides the glyph until multi-select is active) -- with mouse support the box is a discoverable, clickable multi-select affordance at rest; the golden was regenerated and parity holds (both bodies share `build_data`). In the native list those checkboxes are also **clickable** (#88 NF5-5): a mouse press in the 2-cell gutter toggles that row's multi-select (`_on_mouse_down`) and suppresses the ensuing activation, while a click on the row body activates -- so single-click still opens a row, and the gutter is the mouse multi-select affordance (`test_native_list_checkbox_click_toggles`).

**NF5-5 flip -- native list became the default.** Once parity was proven, the
native body became the standard render path: `_PickerNativeData` owns focus,
cursor, scroll, sticky section headers, and clickable checkbox gutters. The
temporary rollback hatch and the legacy text-line body were later retired when
the Picker moved to `worktree-manager/`.

> **Retirement note (Phase 6).** These NF sections remain as the design record
> for the original bundled Picker implementation. The canonical Picker code now
> lives in `worktree-manager/src/worktree_manager/production_picker/picker_tui/`,
> and the bundled `plugins/agent-worktrees/src/agent_worktrees/picker_tui/`
> package was deleted after parity landed. agent-worktrees now owns only the
> engine boundary and the non-UI support primitives.

### Native Windows pre-tool entry

For `powershell` and `pwsh` events, `hooks.json` uses a disjoint `exec` entry:
`cmd` runs `scripts/tool-hook.cmd`, which starts one stdlib-only
`hook_client.py` with `python -S` and no PowerShell. Without a usable
interpreter or client it selects `scripts/tool-hook-fallback.ps1`, which runs
the PowerShell implementation described below. See
[hook architecture](../../../docs/patterns/hook-architecture.md) for the
`exec-client` contract.

For the other tool names, `hooks.json` dispatches through
`scripts/pre-tool-hook.ps1` (or its installed `bin` copy). Its Windows command
entry and transitive membership/policy path never start Python. A partial installation reports unavailable evaluation,
without invoking a standalone compatibility client. Existing sessions that cached the old command keep
using `hook_client.py`; a payload refresh is not proof their command changed.

The declared scripts root, native script and admission-helper filesystem paths
use `IO.Path.Combine` directly. A prepared native read therefore does not
initialize `Microsoft.PowerShell.Management` merely to join these fixed child
paths. Source/context/legacy selection remains installation-scoped; no runtime
resolver, installer or service ensure runs in a tool callback.

With current prepared membership, `view`, `rg` and `glob` can return without Python,
IPC, repository discovery or runtime selection. `hook-read-policy.json` binds
that exemption to the exact normalized sources of all four guards. Missing,
changed, linked or unrecognized guard/contract files require resident policy;
installation-context admission is never skipped. Regenerate the contract with
`python tools/render-hook-read-policy.py` after guard changes. The deployment
contract tests also exercise each real guard's read decision, not just hashes.
A hot active pre-tool stop can return natively; invalid/unsupported flag state
keeps the normal guard path and its diagnostic.

For single `bash`, `powershell` and `pwsh` events outside installation cells,
the command entry prepares native membership only when the event qualifies for
the source-bound read proof. Other commands still reach the selected resident,
which performs its own current membership and policy checks; skipping the
unused client-side proof does not authorize an invocation. Eligible native reads,
write tools, batches and every installation-context event retain their complete
prepared-membership checks. No published fact is cached across callbacks.

Prepared Windows membership also permits a single `powershell` or `pwsh` event
whose original argument carrier yields exactly one of the no-argument literals
from `hook_pre_relevance.py`'s canonical `SHELL_READ_HEADS`. The same tuple builds
the ordinary client's existing conservative expression; its argument grammar and
contextual refusal are unchanged. Non-command tool metadata remains data, and
the primary command keeps the original guard precedence. A present `toolArgs`
selects that value even when invalid; only its absence selects `tool_input`.
An object supplies the first nonempty string under the original guards' ordered
command keys, derived by the existing renderer from all four identical
`CMD_ARG_KEYS` declarations. Earlier null, empty or nonstring values are skipped;
an earlier whitespace or protected command is not skipped for a later safe value.
A raw string supplies the whole command. The native consumer does not parse
shell syntax, normalize text or decode JSON argument strings.
Bare commands outside that exact tuple, shell command aliases, quotes,
substitutions and redirection retain original policy. Argument-bearing commands
have the additional conservative proof described below.
`toolCalls` still takes precedence over top-level tool fields.

The existing version-1 contract carries optional `nativeShellReadCommands` and
`nativeShellReadDependencies`; the latter binds the canonical relevance source
in addition to the four original guards. Current source/control/admission checks
remain live. Missing, invalid, old or drifted literal-proof data declines this
optimization without retiring existing read/write proofs. Prior readers ignore
the additive properties and keep their original shell path; readers limited to
primary object arguments retain fallback for other carriers. The additional
carrier selection uses the same declaration and original guard-source bindings.
Optional `nativeShellReadCommandKeys` supplies ordered selection data, not another
permission list. Its absence preserves the command-only object baseline and raw
strings; a supplied empty, duplicate, nonstring or over-128-key list declines shell
exemption. Older command-only consumers ignore this addition and retain fallback
for alternate keys; they do not enforce the new optimization. No existing form
is retired, and rollback to older data or readers retains its original path.
There is no new caller syntax or package-version handshake. Regenerate the
contract after relevance-source changes too. Eligible events return an empty
no-op response without runtime selection, policy-worker startup or Management
module initialization; that is not an explicit permission grant. Protected and
uncertain events retain the complete invocation and original guard decisions
through the selected resident. Nonmatching PowerShell commands with an object-command or
raw-string carrier can additionally read the bounded contract while declining
the proof; their source hashes are not scanned merely to reject an undeclared
command.
The original anchor guard also applies its own fact-independent no-write shell
predicate before loading the anchor inventory. Write commands retain the same
inventory, target and live break-glass checks.

Prepared membership also permits complete all-read native batches of
`view`, `rg`, `glob` and those exact-literal `powershell`/`pwsh` calls.
Each shell member selects only its own `args`, never a top-level fallback.
The existing literal and command-key declarations are loaded once, and the
shared guard/dependency sources are verified once per event, not per member.
Shell members additionally require the original relevance-source binding.
Any uncertain or protected member declines the whole read proof; later safe
members cannot rescue it. Older readers retain whole raw fallback for shell
batches, and absent optional command-key metadata retains command-only selection.
Read and write branches share one strict batch-envelope
validator: 1..128 dictionary members, nonempty string names and only
`name`/`args`/`id` keys, including when a caller supplies a key named `Keys`.
Every member must be a recognized read before the read exemption applies;
batch members override top-level tool fields through the original normalization
contract. This proof additionally binds the existing target-form and map-reader
sources, without reading target inventories or interpreting read arguments as
shell commands. Missing prepared evidence or incompatible source contracts,
empty/malformed/oversized envelopes and unsupported members retain the original
route. A later write must still satisfy the complete write proof below or use
the original raw-event evaluator.

Optional `nativeShellReadArguments` version 1 extends this same proof to one or
more unquoted ASCII arguments on the original read heads. The existing renderer
extracts the original relevance expression, all three guards' write-search
expressions and both original PR-close invocation expressions without importing
their owners. Only the explicitly supported ASCII boolean regex syntax and
original case-insensitive flags are translated; named captures become
noncapturing groups. Unsupported source expressions, flags or syntax stop
generation. The native reader uses invariant case-insensitive matching, requires
the whole original read expression and declines any original write or PR
invocation match. Rejecting a whole PR invocation is deliberately conservative:
it can decline an API read that the original close finder would not mutate.

This applies only to argument-bearing commands; no-argument literals retain their
ordinal comparison. ASCII spaces/tabs and original bare path/option punctuation
are accepted without rewriting the command. Unicode, other whitespace, quotes,
JSON strings, substitutions, separators and redirection retain whole raw
fallback. Missing or invalid optional argument facts decline that argument proof,
not an independently valid literal proof; a batch needing an unproved argument
member falls back whole. Literal-only prior readers ignore the addition and keep
their old argument path. New readers with old declarations do likewise. No form
is retired and no caller or package-version handshake is added.

The declaration remains bounded to 4096 bytes. Compiled predicates are local to
one event and reused across members; the same declaration is loaded once and the
same shared sources are verified once. Original source/input/member bounds,
current control/context/admission checks remain
unchanged. This is native source-proof optimization, not a new permission table,
shell evaluator, runtime rollout or installed/composed-throughput qualification.

For prepared Windows membership, the original guards' native write
names (`create`, `edit`, `str_replace`, `str_replace_editor`,
`str_replace_based_edit_tool`, `write`, `write_file`, `insert`, `new_file` and
`multi_edit`, plus recognizable `apply_patch` calls) can also return natively
when current Git metadata proves every target belongs to that same linked
worktree. Targets include the original direct path aliases and one-level
`edits`, `files` and `changes` entry aliases. Each structured list and each
call's distinct raw targets retain the original 128 limit; the complete event
also has a conservative 128-distinct-raw-target ceiling. A native batch may contain at most
128 calls, limited to those writes and optional `view`, `rg` or `glob` reads,
with at least one write. The entire envelope and every target must qualify;
batch members take precedence over top-level tool fields, as in the original
`tool_call_forms.py` normalizer. Membership, source identity, configuration and
inventory checks are shared within the event, not repeated per call.
The shell reads the live stateless configuration and the
original complete guarded-anchor inventory and posture view; it does not
cache an allow decision or infer anchor protection from posture rows alone.
Inventory identities are validated lexically without filesystem probes of
unrelated repositories; current source and target paths retain live checks.
Stateless checks retain the original guard's universal-newline, whitespace
and leading-dot path normalization, including the normalized basename.
Protected personal-state paths, anchors, foreign or nested repositories,
unsupported batch members, unrecognized patches, nested or incomplete structured entries,
malformed/oversized batches,
unsupported paths and incomplete evidence retain
the original raw-event policy path. Eligible installation cells retain the
same complete native membership proof; unprepared cells retain validation.
This exemption additionally fingerprints the original target-form and map
readers in `hook-read-policy.json`. Regenerate that contract after either
reader changes. Other shell commands and Git/PR operations are not covered by
this write proof; the exact literal read proof above is separate.
Patch arguments may be objects, JSON objects or freeform patch strings.
The existing collector unions direct/structured aliases with every original
Add/Update/Delete/Move header in every `input`, `patch` and `command` field,
including both move endpoints. Each present patch field must be a string with
a complete Begin/End envelope, at least one original header target and at most
131072 characters; all existing per-call/event target limits still apply.
Fragments, targetless, non-object JSON, malformed or oversized fields retain
the original raw-event policy path. This is a conservative relevance proof,
not a replacement patch parser or validator.
Argument strings containing literal original header lines retain their raw
interpretation before JSON decoding, so permissive JSON comments cannot hide
a target that the original strict guards would inspect as freeform input.
The native entry uses the prepared admission function directly. Missing,
incompatible or stale prepared evidence never invokes the Python admission helper.

The single-read contract hashes four bounded guard sources; all-read batches
add the two existing normalizer/reader sources (at most 128 KiB per file).
Source checks are per event, not per member. The shared envelope validation can
run again when an ineligible read batch proceeds to write proof, but performs
no process, filesystem or topology work. This is not a daemon-published worktree-policy cache and
does not claim zero filesystem cost. Exact fingerprints deliberately prevent a
partial helper upgrade from reusing a stale exemption. A future lifecycle- or
daemon-published generation may replace this repeated check after its own
freshness/admission contract is qualified; no parallel runtime selector is added.

Other Windows input uses the existing authenticated loopback resident transport.
Both discovery and the reply must advertise `native-tool-policy-v1`; the request
binds the advertised resident generation. The elected resident performs managed
membership and current original-guard evaluation in process, including complete
native batches, and receives only the caller's named guard/nudge switches, never
caller-selected installation roots. Its original non-native request form remains
available to older callers. New callers facing an old, missing, closed, stale or
incompatible resident report unavailable evaluation without an interpreter
fallback, retry, service start or provider-version guess. Namespaced Windows
requests additionally require current prepared installation-context admission;
they never validate a cold cell by starting the Python SDK or substitute the
legacy root.

When `sessionId` is absent, transport resolves it from the caller's
`COPILOT_AGENT_SESSION_ID` before resident admission. Explicit payload values,
including null, are preserved. Missing caller environment becomes an explicit
null, never a fallback to the resident's session identity.
The same boundary resolves an absent `cwd` from payload `workingDirectory`,
then caller `COPILOT_PROJECT_DIR`. Explicit values, including null, are preserved;
an absent caller directory becomes null rather than the resident's directory.
Pre-tool transport reads its own Windows token without requesting elevation and
forwards that Boolean separately from policy switches. Native cross-repository
evaluation uses this caller value, never the resident's token; missing or invalid
values retain non-elevated restrictions. Standalone guard calls keep their existing
process-token behavior.

Roster collection and serialization use a context-local project selection and
do not hold the resident's shared policy-admission lock. The authoritative
projection acquires that lock only for its atomic database commit and in-memory
publication, after JSON serialization and index/observation preparation.
Commit takes policy state before activation, matching control transitions;
activation remains held through post-commit bookkeeping after policy state is
released. Preparation holds neither lock nor the projection writer lock, and
commit rejects a changed publisher or lifecycle boundary. Under the lock it
rechecks lifecycle priority, governance, elected ownership, resident generation,
and the activation epoch: closed admission, reactivation, or superseded
ownership rejects publication and retains the prior complete roster without
renewing its freshness. Concurrent data changes during a sweep (hook mutations,
native tracking writes, change notifications, dependency updates, or active
native writers) do not abort an otherwise valid completed publication: the sweep
still publishes and renews freshness, queues a throttled follow-up sweep for the
project so updates coalesce without stun-locking (preserving targeted incremental
paths when only targeted change notifications arrived mid-sweep, and holding
pending incremental targets while a project is intentionally deferred behind its
change throttle), and defers explicit point-refresh receipt completion until a
clean sweep observes no intervening change. Non-roster early wakes (such as
status-bar segment invalidations, observation wakes, or allocation ticks) never
fan out full roster publications to fresh projects; hook mutations matched
against published worktree snapshots enqueue targeted 1-of-N refreshes (including
symlink aliases and `fallback_cwd` for unknown-scope shell commands) without
dragging unrelated projects, cold/error observation demand queues a coalesced
targeted wake for the affected project or worktree, `handoffWake` routes through
targeted snapshot lookup (falling back to an untargeted resweep when unknown),
and `RosterPublishCadence` tracks whether each completed publication actually ran
incrementally so full-publish fallbacks reset the periodic backstop cleanly.
Explicitly read-only hook, batch and shell traffic leaves the epoch
unchanged; unknown-scope mutations still mark the epoch changed for follow-up
and point-refresh deferral, and lifecycle events still fence publication.
Optional advisory hook files retain their
separate publisher ownership and never authorize a policy decision.
An explicit point refresh incorporates its own reconciled record into the
observation. Its same-thread, same-record notification is delivered directly to
the bound resident. A temporary save subscriber qualifies the exact YAML record,
so another record sharing the checkout path cannot inherit its exemption.
The exemption is provisional until the returned record
is rechecked under its record lock after save subscribers finish. Verification
includes every dataclass field, including opaque persisted metadata
excluded from ordinary record equality; only transient reporting context is ignored.
Failed reconciliation or a later subscriber write marks the observation changed
(deferring receipt completion and scheduling a throttled follow-up). Other
records, other threads and changes after verification behave the same way.
Point-refresh receipt reads and encoding also run outside the runtime and
request locks. A short final request-identity check refuses to attach a prepared
receipt after that request was cleared, replaced or rejected.

Unavailable native policy replies can carry a bounded refusal reason, including
`state-lock-busy`, `deadline-expired`, `lifecycle-priority`, `lifecycle-runway`
or `governance-deferred`. The PowerShell pre-tool warning includes recognized
reasons without converting an unavailable reply into permission. Older replies
without a reason retain the generic warning; older clients can ignore the
optional reason and still refuse the same unavailable result.

Native frames do not establish the caller's GitHub account/host authority or a
caller-owned external-observation scope. The original supersede guard still
classifies close attempts and honors the forwarded switches, but its identity
and PR lookups report unavailable instead of using resident credentials or
starting `gh`. No raw subprocess, timed-out observation descendant or
compatibility worker is created on this path. Independent denials remain in
force; unavailable is not permission. Standalone observation ownership is
unchanged.
Repeated recovery context is deduplicated per boundary within one request.
Native result text is limited to 60 KiB of ASCII-escaped standard JSON including
Windows PowerShell 5's expansion of HTML-sensitive characters, reserving space
inside the existing response frame and the client reserialization. Confirmed decisions are retained;
excess context is truncated before a decision reason, with an explicit notice.
An oversized reason retains its prefix and a truncation notice. Maximum-batch
controls cover both repeated unavailability and large valid guard responses.
An expired native request starts no guard work. Evaluation checks the original
monotonic deadline before each next guard load and decision, including across
batch members. Exhaustion retains decisions already obtained and marks remaining
evaluation unavailable. This is cooperative between-guard cancellation, not
preemption of an in-progress local guard or an extension of the client clock.

The transport has one 500 ms allocation/connect/write/read budget. Pre-tool
requests retain the existing 2 MiB newline-frame bound; post requests and typed
responses remain bounded to 64 KiB. Pre-tool requests
preserve the complete invocation. Post-tool requests discard only `toolResult`
and `tool_result`, which accounting and target invalidation do not consume.
An ambiguously delivered post request is not resent and its completion remains
explicitly unconfirmed. This changes neither the POSIX Python entry nor the
separately selected SDK pilot below. A source change does not update cached
commands or prove installed/composed latency.

The prepared post-tool entry validates native membership once for the current
event and passes that result to its prepared read helper. Direct helper calls
still perform their own validation by default. This is same-call reuse, not a
cross-event cache; fact freshness, accounting and demand notification remain
unchanged.

Unavailable evaluation
returns bounded recovery `additionalContext` without a fabricated permission
decision; it is not authorization or proof that policy was satisfied. Confirmed
protected violations retain their existing deny/ask outcomes.

Native JSON readers reject non-object roots before PowerShell can enumerate
a singleton array. On PowerShell 6+, the pre-tool reader reuses managed
admission's same-engine JSON helper instead of initializing the JSON cmdlet
again. This covers event, stop-state and policy-response decoding without a
child interpreter. PowerShell 5 retains its existing plain serializer and
metadata behavior. Empty, malformed and unsupported resident responses report
unavailable evaluation without a permission decision.
Strict hot-stop responses explicitly serialize `{}` without loading guards;
legacy command-hook stop/no-op responses retain their empty-output behavior.
Stop overrides must be fully qualified drive/UNC paths, and contract identifiers
must be strings; relative overrides or array-valued identifiers retain policy.

### Standalone policy-worker compatibility

The standalone Python entry and opt-in SDK pilot retain their caller-owned
worker. The native Windows command entries do not select it.

The worker publishes an event-local monotonic settlement deadline 23 seconds
after receipt, leaving two seconds for response inside its 25-second execution
limit. Policy evaluation reserves three of those seconds for owned cleanup.
On POSIX that deadline is additionally capped by the public
`enclosed_budget().execution_deadline`, leaving the guardian's own cleanup and
completion frame before the parent reader cutoff. Advancing execution alone
does not reserve enough time for slow settlement. Policy evaluation reserves three of those seconds for owned cleanup.
Cross-repo and supersede observations share the remaining decision clock;
supersede calls use the public `OwnedExecutionBudget` SDK seam with 64-KiB stdout
and 4-KiB stderr caps. Each PR observation retains its 15-second individual cap
but cannot renew the aggregate clock. Confirmed deny takes precedence, and a
settled late observation timeout preserves an accumulated ask. The standalone/SDK
28-second adapter and 30-second host limits are unchanged.

SDK acquisition is lazy for supersede observations: an absent SDK cannot
suppress an intact cheap guard's denial.
Legacy command mode evaluates its non-observation guards first, retaining their
decision before native observation admission. A deferred owned frame evaluates
only PR observations in the child, so cheap guards are not evaluated twice.
Unavailable admission merges recovery context without discarding a confirmed
denial or ask. All supported tool/argument aliases use the guard's same classifier. SDK-capable legacy PR observations use
the same enclosing worker owner while preserving silent empty legacy outcomes.
POSIX observations explicitly borrow their enclosing guardian's native group;
Windows retains strict nested Jobs. A cleanup failure keeps the accumulated
decision with its retained custody and emits only a bounded internal pending
envelope. The adapter forwards that decision only after the enclosing SDK's
positive native settlement callback; unknown enclosing cleanup stays pending.

For standalone policy-worker clients, explicit installation cells are validated through the existing native
installation-context helper before the read-only runtime resolver selects the
owning slot. A missing/invalid cell or unavailable owning interpreter produces
nonblocking recovery context, without substituting an ambient Python lacking the
owned-process SDK or asserting that installation validation succeeded.

### Ordinary hook demand and idle retirement

The existing resident retains a two-minute monotonic grace period after an
authenticated pre/post-tool response is successfully written before its request
deadline. Completion is recorded before the active-handler count drops; idle
retirement observes that grace after its in-flight checks. Rejected, malformed,
failed, late and non-tool requests do not renew it.

This observation is transient server-local state, not a client read receipt,
session-liveness assertion or ownership grant. It starts no monitor, scans no
CLI processes, writes no demand file and does not wake a sweep or add projects
to refresh. After completed traffic stops, normal empty-sweep retirement resumes.
Admission closure, accepted-work draining, supersession, governance and explicit
shutdown keep their existing independent rules. An absent endpoint retains
the caller's documented unavailable/fallback behavior; missing-endpoint recovery is not supplied by
this retention path.

### Opt-in resident pre-tool pilot

`AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION` is a launch-time choice shared by
the extension and command entries. Unset, empty or `command` keeps the command
implementation and registers no SDK callback. Setting only
`AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON` no longer activates a second hook.
An invalid selection retains command mode and reports a bounded diagnostic.

Exact `resident` selects the SDK implementation. Command paths yield only
with the live-process handover proof described below. The PowerShell shell
wrapper invokes the native entry before reading stdin; that entry leaves the
payload directory, reads the event, and checks proof before evaluating
command policy. Without valid proof, command paths evaluate the event normally.
The internal strict Python policy entry remains
available to the selected resident implementation; it is not a second hook.
The same mode must be inherited by the host and its extension/command children.
Changing one child environment or hot-editing a running session is unsupported.
No hook settings, registrations, services or installed runtimes are rewritten.
Enable resident only after the extension and every actually invoked command
helper support this mode contract. Older helpers ignore the ENV selection and
can still evaluate policy; keep command mode throughout mixed-version upgrades
and rollback. Payload availability alone does not prove cached helper currency.

Resident mode uses the owning installation's slot interpreter. An explicit
absolute `AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON` wins; otherwise the
extension reads the installation runtime's existing `current-version`, then
`last-known-good`, selector and accepts only a slot with a valid completion
marker and an unlinked environment. It never guesses the newest slot, and an
unresolved runtime keeps the policy construction boundary below. This
interpreter resolution reads files only, so the launch-time selection carries
no version-scoped path.
If policy construction fails, the selected SDK hook returns recovery context
without a permission decision; a failed diagnostic reporter is retained in that
context. No handover proof is published, so the command entry stays active.
Selection uses no discovery RPC, helper process, timer or second runtime selector.
Native hook discovery is configuration inventory, not proof of live dispatch,
and is deliberately not used to arbitrate implementations.

`resident-handover.mjs` publishes `agent-worktrees-resident.json` in the existing
session-state directory under absolute `COPILOT_HOME` (or `~/.copilot`). After a
valid evaluated pre-tool result, or successful post-tool delivery/fallback, it
atomically publishes that event kind's flag, session ID, extension PID and
process-start identity. Lost admission, invalid SDK input, a pre-tool stop, or
failed/incomplete evaluation withdraws that kind. Boundary/truncation diagnostics
never establish proof, even when a confirmed deny/ask is preserved in the reply.
Orderly process exit removes its own proof. Missing session directories are not created.
The PowerShell, Bash and Python readers accept only a bounded, known-schema,
same-session proof naming a live process with the same start identity. A stale
PID, missing/invalid proof or unsupported platform retains normal evaluation.
PowerShell supports Windows and Linux; Bash/Python prove Linux processes.
Their fast prefix path requires the CLI's compact, first-key `sessionId`; other
serializations evaluate normally. Internal strict and local-fallback entries
never yield to the proof.
Windows captures the exact native creation FILETIME with one asynchronous,
windowless PowerShell query after the first successful callback; it never
estimates process birth from wall time or accepts a tolerance. Until that
bounded query completes, or if it fails, command hooks remain active. Withdrawal
and exit cannot resurrect evidence when that pending query completes.
Withdrawal checks the file's current writer before rewriting either flag;
a replacement writer's proof is left untouched, and read failures remain
retryable.

This is process-lifetime fallback, not an atomic per-event ownership transfer.
The first event may reach both paths before proof publication; there is no
exactly-once post-tool accounting claim during that transition. A callback
failure withdraws proof for subsequent events, not retroactively for a command
entry that already yielded. A disconnected SDK transport in a still-live
extension process cannot be detected from this proof. Host lifecycle
qualification remains required before enabling the pilot.

The callback retains its verified read-policy generation in memory and checks
source metadata before reuse. Partial upgrades, malformed policy and changed
generations retain policy evaluation. Bounded reads retry once for metadata
that settles during first access. The shared pre-tool stop remains a hot read,
not a startup-cached boolean. Explicit installation contexts never use the
default-installation read exemption.

The read exemption covers every tool outside the `hooks.json` preToolUse
matcher, not only `view`, `rg` and `glob`. Each guard returns no objection for
those tools, and the exemption stays bound to the attested guard sources.

On Windows a matched event is first evaluated by the selected resident, with the
same `nativePolicy` request the Windows command hook sends. Discovery, the
rendezvous and capability checks and the transport bounds are those of the
resident post-tool path below. The request forwards the same switches as the
command hook, plus `callerElevated`. That answer comes from one `IsUserAnAdmin`
probe run with the configured interpreter. It is cached for the process because a
running token cannot change, and an unknown answer is never guessed. A refusal,
invalid reply, timeout, missing rendezvous or unknown elevation is unavailable.
So is a non-deny reply carrying a boundary advisory, such as a guard the resident
could not evaluate. A non-deny reply whose text was truncated to fit the 60 KiB
response is treated the same way, because truncation may have removed a later
boundary. Unavailable evaluation falls through to the strict Python policy below
for the same event. A deny is accepted as is.

The resident must also be evaluating the caller's own guards. A monitor that
predates a payload update would otherwise judge events with guard code the
caller no longer ships. The callback therefore requires the
`native-tool-policy-revision-v1` capability and sends `policyRevision`. This is
a SHA-256 over every source a decision can execute (the guards, their imports,
`hook_client.py`, `hook_pre_policy.py` and `hook_runtime.py`, listed in
`native_tool_policy.POLICY_SOURCES`), with line endings normalized. The callback
caches it by file stamps. When the resident constructs its hook policy, before
the guards are first imported, it records the same revision and the stamps of
those files. It refuses a request whose revision differs, or whose recorded
files have been replaced since, and the callback then runs the Python policy.
`hook_client.py` and `hook_runtime.py` are already loaded when that record is
taken, so a replacement in that short interval is not detected. The callback has
already admitted the session with its own membership check. If the resident's
membership check does not admit a revision-bound request, it refuses with
`session-not-admitted` rather than returning an empty result for guards it never
evaluated, and the callback runs the Python policy. The Windows command hook does
not send `policyRevision`, so its requests keep their existing behaviour,
including the empty result for a session the resident does not admit. Each accepted
outcome is therefore either the resident's complete evaluation of the caller's
guard sources, as the default command hook accepts it, or the full local
evaluation.

Events that need the caller's own context skip the resident and use the Python
policy. These are installation contexts (`COPILOT_EXTENSIONS_CONTEXT`),
`apply_patch`, `multi_edit` and multi-call events. They also include shell
commands whose arguments contain `close` or a `\u` escape, a superset of the
commands the supersede guard must observe through `gh`. POSIX keeps the Python
policy for every matched event.

Non-exempt operations enter `hook_policy_process.py`, which uses the existing
owning runtime's `agent_procutil.owned_process.run_caller_owned` API to run only
the standalone `hook_client.py`. SDK `workingDirectory` is passed as
command-policy `cwd`. The pilot uses
`preToolUseStrict` (the internal `--require-policy` entry) evaluates current
standalone policy directly, without reusing an older daemon decision. Missing
individual guards reach per-component evaluation; another healthy guard can
still confirm a protected violation. Present source files retain their bounded,
regular-file and decoding checks. Missing core client/worker/helper files remain
unavailable infrastructure, not successful evaluation.

Process, decoding and response failures produce bounded recovery context without
a fabricated permission decision. Diagnostic logging may be deduplicated, but
context is returned for the current failed occurrence. An older client that does
not recognize the strict entry emits no decision; the resident adapter reports
that uncertainty without silently invoking the older non-strict entry.

A successful strict policy evaluation always serializes its JSON object,
including an empty no-op decision. Legacy command-hook no-ops remain silent.
The adapter never interprets unexplained silence as approval. Its bounded,
deduplicated error categories distinguish empty or malformed responses and
process failures without reflecting arbitrary exception or response text.

The resident adapter keeps its stdin lifetime writer open until completion or
cancellation. EOF terminates the actual worker behind a Windows venv launcher;
the existing SDK retires the policy's owned child scope on timeout, normal
completion and caller death. This is finite child-process custody, not a new
daemon, runtime selector or host command-hook handback. An unavailable owning
SDK reports unavailable evaluation without installation or provisioning. The policy budget
remains 25 seconds within the existing 28-second resident boundary.

Each strict guard must return either no objection or a well-formed supported
decision. Malformed lists, statuses, field types and unknown responses contribute
an unavailable-component diagnostic rather than a permission decision. Evaluation
continues so independently confirmed deny/ask outcomes remain intact. Raw stderr
is forwarded only after successful, valid policy responses, preserving successful
warnings without repeating failing tracebacks.

Guard-chain evaluation lives in the standalone `hook_pre_policy.py` helper.
Every installer declares it in the helper closure. A missing helper returns
bounded recovery context from either standalone entry, not a silent successful
evaluation. Errors identify the owner/boundary, effect, existing inspection path
and retry safety without reflecting event arguments or arbitrary exception text.

Compatibility command entries stream the selected helper response instead of
buffering unbounded output. If an invoked legacy helper fails, they preserve its
stdout and report unknown output completeness on stderr without appending another
JSON object or evaluating policy again. A corrupt partial response is not thereby
made valid. Actual host handling of partial JSON and model admission of pre-tool
`additionalContext` remain qualification limits; stderr alone does not establish
agent-visible recovery delivery.

Installation-owned shim currency includes the client, both policy helpers,
native entry, read contract and native runner. An already-current runtime must
therefore repair missing or changed bin companions rather than skipping them.

SDK hooks are awaited decisions, not passive event listeners. The host must
approve registration before a resident-mode session may perform work. Process
exit or missing proof restores command evaluation, but a callback connection's
disappearance while its extension remains live does not. Use command mode until the host's
registration/failure/unload lifecycle is separately qualified; never select
resident in a retained session as a workaround for missing handback support.
The selector does not claim atomic reconfiguration or measured speedups. Transition
only after matched complete dispatch/cleanup measurements demonstrate a gain
without policy or lifecycle regression. This opt-in remains a pilot, not automatic
fleet migration. It closes the staged-convergence seam in
`visions/native-convergence/README.md` without weakening existing policy.

ACP and other hosts without a qualified extension registration/lifecycle keep
`command` mode. Do not export `resident` as a machine-wide default: the ENV value
selects a qualified session launch, not a feature-detection or failover mechanism.
ACP command-hook compatibility and measured whole-path gains remain transition
gates, not inferred benefits of moving code into an extension.

### Opt-in resident post-tool path

`AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION` is a separate launch-time choice that
the extension and the post-tool command entries share. Unset, empty or `command`
registers no SDK post-tool callback. An invalid value keeps the command hook and
reports a bounded diagnostic. Exact `resident` registers `onPostToolUse` only
when `COPILOT_EXTENSIONS_CONTEXT` is empty. The command wrappers, the cached
`post-tool-hook.ps1` entry and `hook_client.py postToolUse` additionally require
the same-session live-process handover proof before yielding. `hook_client.py postToolUse
--local-fallback` is the explicit local advisory entry and never skips.

SDK post-tool callbacks fire for every successful tool, so the callback filters
to the same tool set as the `hooks.json` matcher. For a matched tool it reads
the default installation's `status-monitor.lock`, validates its TCP rendezvous
and `native-tool-policy-v1` capability, and sends one `nativePolicy` request.
Discovery and advisory roots mirror the command wrappers, which start in the
home directory, so a relative `AGENT_HOME` never resolves against the
workspace. On Windows the callback discovers the lock under `AGENT_HOME` when
set, resolving a relative override against `USERPROFILE`. On POSIX it discovers
under `$HOME`, as `hook_client.py` does, and the local fallback runs from
`$HOME` with `AGENT_HOME` unchanged, so its advisory state matches the bash
wrapper's.
That request carries the SDK event (`workingDirectory` as `cwd`, with the tool
result removed) and the forwarded advisory switches the command client sends.
The monitor's existing post-tool handler performs accounting, target
invalidation and nudge computation and returns optional `additionalContext`,
which the callback relays unchanged. No permission decision is involved.

The request, reply and lock reads use the command transport's bounds: a 500 ms
budget, a 64 KiB message limit, no linked runtime-root ancestors on Windows and a
stable lock read that never reads more than the lock limit plus one byte. Locks that describe a prepared installation are rejected rather
than borrowed. A refusal, invalid reply, timeout or missing rendezvous is
unavailable. On Windows the callback reports it once per reason and returns no
context; a timed-out request may already have been delivered, so it is never
replayed. On POSIX the callback runs `hook_client.py postToolUse
--local-fallback`, the same local advisory the command client runs after a
refused request. The request and that fallback share one two-second callback
deadline, which reserves time to stop the fallback process. A fallback that would
overrun receives SIGTERM, then SIGKILL after a short grace, and the callback
returns only after the child's exit is observed (or, if exit cannot be confirmed
within the reserve, reports it as unreaped). The overrun is reported once and
returns no context, whereas the command
client's fallback can run until the host's hook timeout. If the callback cannot be constructed, it is registered as a
no-op and the failure is reported. It publishes no proof, so the command entries
continue serving this launch.

The callback runs in the extension process: it starts no shell, interpreter or
helper process on successful native delivery. Handover uses the session file
above, not a discovery RPC or timer. The
host still starts the matched command entry's shell, because a hook file has no
conditional skip, and a proven entry exits before loading its policy script or Python. So
the shell start remains per matched call, while the post-tool script,
interpreter and IPC client work move into the extension. It is not the default for the same reasons as resident pre-tool.
Command skipping depends on the extension loading, ACP and other hosts have no
qualified extension lifecycle, and the host and its children must inherit one
launch-time value. Enable it per qualified session launch, together with
resident pre-tool when that is selected, and keep `command` through mixed-version
upgrades. Older command helpers ignore the value and would still run.
