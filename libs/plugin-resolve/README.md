# plugin-resolve

Shared, **vendorable** plugin resolution for the Copilot CLI **and** Claude Code
conventions — given a **repo directory** or a **marketplace directory**, resolve
plugin config across *both* families, **Copilot-native preferred, Claude
fallback**.

Distribution name `agent-plugin-resolve` (dependency-confusion-safe); import
module `plugin_resolve`. Pure-stdlib, fail-safe. Mirrors the vendored
`config_migrate` / `ssh_manager` / `zdd` libs.

**In dev**, every consumer's `pyproject.toml` references this library through
a `uv`-editable canonical pointer (`vendor-pointer-generalization` effort,
Phase 1), so there is no per-plugin dev copy to keep in sync. **At release**,
`tools/materialize_main.py` rewrites that pointer into a real, promoted copy
at `plugins/<plugin>/libs/plugin-resolve/` for each consumer -- non-editable,
so a published plugin installs a self-contained source tree.

## Why

Copilot CLI recognizes both its own conventions and the Claude conventions it is
compatible with:

| Concern | Copilot-native | Claude (fallback) |
|---------|----------------|-------------------|
| Repo plugin settings | `.github/copilot/settings.json` (+ `.local`) | `.claude/settings.json` (+ `.local`) |
| Marketplace manifest | `.github/plugin/marketplace.json` | `.claude-plugin/marketplace.json` |
| Plugin manifest | `plugin.json` | `.claude-plugin/plugin.json` |

Our plugin-rollup logic (agent-bridge own-plugin `--plugin-dir` staging;
agent-codespaces repo-scoped propagation) must resolve **both**. This lib is the
one place that encodes the locations + precedence, so the callers don't each
re-implement it.

**Precedence:** Copilot-native wins over Claude on a key conflict; within a
convention, `settings.local.json` overrides `settings.json`.

## API

`plugin_resolve.remote_identity.normalize_remote` owns the shared network/local
Git remote parser. Plugin activation retains its existing compatibility export;
SSH discovery uses the same network normalization without introducing another
runtime dependency. Network keys preserve path case and decode URL paths;
SCP remotes with or without a user are recognized before URI scheme parsing.

```python
from plugin_resolve import (
    read_repo_settings,     # repo dir -> RepoPluginSettings(enabled, marketplaces)
    marketplace_source_kind,# declared marketplace -> LOCAL | REMOTE | INVALID
    load_marketplace,       # marketplace dir -> Marketplace(name, plugin_root, plugins)
    plugin_dir,             # (Marketplace, name) -> local plugin source dir | None
    resolve_repo_plugins,   # repo dir -> ResolvedPlugins(resolved{src->dir}, unresolved[])
)
```

- **`read_repo_settings(repo_dir)`** — merged `enabledPlugins` +
  `extraKnownMarketplaces`, native-first/Claude-fallback. Only JSON booleans are
  accepted as enablement values.
- **`marketplace_source_kind(name, settings)`** — distinguishes supported local
  and remote marketplace declarations from malformed/unknown source kinds.
- **`load_marketplace(dir)` / `plugin_dir(mp, name)`** — locate + parse a
  marketplace manifest (any recognized location) and resolve a plugin's on-disk
  source dir. Relative sources resolve against the **marketplace root** (honoring
  `metadata.pluginRoot`) only when the canonical target remains contained there
  and its manifest has the exact plugin identity. Duplicate names, path/symlink
  escapes, malformed identities, and object sources are unresolved.
- **`resolve_repo_plugins(repo_dir)`** — the high-level answer: which of a repo's
  **enabled** plugins resolve to a local on-disk source dir (via a local
  `directory`/`local` marketplace such as the `.ai` standard), and which don't
  (`unresolved`, e.g. remote). Never fetches, never mutates global config.

## Local registration identity mapping

A same-machine consumer can preserve a local marketplace registration key
while explicitly declaring its expected manifest name:

```json
{
  "extraKnownMarketplaces": {
    "tools-local": {
      "source": {
        "source": "directory",
        "path": "./.ai",
        "manifestName": "tools"
      }
    }
  },
  "enabledPlugins": { "reviewer@tools-local": true }
}
```

`marketplace_manifest_name(key, settings)` supplies the expected identity.
Without `manifestName`, the manifest must still match the registration key.
An explicit empty, non-string, or mismatched mapping remains unresolved;
`stableId` never bypasses identity validation. This mapping applies only to
local directory sources and preserves marketplace-qualified reference keys.
Agent-bridge passes the resolved source directories directly as `--plugin-dir`
arguments on the source machine, without copying or globally enabling plugins.
It does not establish marketplace registration or dependency closure on a remote
machine. Other activation libraries must adopt this contract separately.

## Trusted venue preparation

`plugin_resolve.reflection.build_plan` preserves qualified identities, selects
local payloads from the declaring checkout before installed state, and builds
filtered snapshots. The caller's qualified provider/related selection and the
target repository's enabled declarations are the eligibility authority.
Manifest dependency objects are parsed and retained, but never expand that
set or authorize propagation of another plugin. Existing provider filters for
harness-only roles still apply. Required relative assets of selected payloads
retain their source-relative topology. README/contribution links and script
root expressions do not expand the copy to enclosing checkouts. Cache directories,
environment-secret files, linked paths and escapes remain excluded or refused.
Environment basenames (`.env` / `.env.*`) are matched case-insensitively, with
the existing `.example`, `.sample` and `.template` suffix exceptions likewise
case-insensitive. No additional filename patterns are inferred.

`selection_spec` normalizes a legacy source string or a mapping with `source`
and optional `enable` (default `True`). It requires a non-empty string and an
actual boolean, retains source spelling (including paths/spaces), and does not
impose qualified-identity syntax. `selection_cli_args` emits two argv elements:
`--stage-plugin SOURCE` when enabled, or `--stage-plugin-disabled SOURCE` for an
install-only selection. Do not encode booleans in source suffixes or flatten
typed selections through enabled-only resolution results. `build_plan` retains
its qualified-identity checks and first-selection-wins ordering; callers compose
provider/related precedence before passing their selections.

`build_prepare_python` emits the self-contained stdlib-only Python program for
streaming to the receiver's Python stdin, independent of its shell or OS.
`build_prepare_script` wraps the same program in the existing POSIX `python3`
heredoc for script/stdin transports. Both require the actual execution checkout
and support the same opt-in prepared-context frame; neither starts a transport
or changes the productive process's account or environment.
`plugin_resolve.receiver` is the shared streamed stdlib supervisor used by
Bridge's static SSH ACP preparation and agent-ssh's headed CLI preparation.
Its existing bounded process-group/Job contract contains installer descendants
and drains both pipes before returning success, error or timeout; transports
leave time for that cleanup instead of treating local SSH-client exit as
receiver quiescence. The module is shipped as source over the existing channel,
not imported from a preinstalled receiver runtime.

An explicitly selected qualified source whose marketplace is unknown on the
host is a deferred target lookup, not an invented marketplace or a host-cache
fallback. Preparation resolves it against the target's own settings/catalog,
including a selected non-default plugin, before publishing local registration.
An undeclared target marketplace or absent selected target payload fails closed.
The target-side `plugin_resolve.preparation.prepare` completes every local copy
and remote installation before registering anything in the target checkout.
Remote plugins use the supported `copilot plugin install` command with an isolated
`COPILOT_HOME` beneath the checkout's Git-local `copilot-venue-plugins` state.
The native Git marketplace clone cache (`COPILOT_CACHE_HOME`) is separate from
that per-checkout home. Only a marketplace declaration of exactly the form
`{"source": {"source": "github", "repo": "OWNER/REPO"}}` is shared: it uses one
persistent cache at `copilot-venue-native-cache/<key>/cache` in the repository's
common Git directory, where `<key>` is the first 16 hex digits of the SHA-256 of
the canonical declaration. Every worktree of that repository therefore shares
one cache per such declaration, and normal completion does not remove it; a new
worktree reuses a verified clone and refreshes it natively rather than starting
from an empty cache. Any other declaration (a pinned `ref` or `sha`, a `path`,
or a non-GitHub origin) keeps a private temporary cache for that preparation. Its
plugins of the same declaration share it and it is removed when the preparation
ends. Native catalog metadata is read from the cache and retained in the
completed operation receipt; legacy persisted caches under an installation home
remain readable.

The completion marker `<key>/.native-cache-complete.json` records the full
declaration and is written only after the native commands for that source
succeed. Before reuse, the cache must verify: the marker equals the requested
declaration, at least one clone exists, no clone path is linked, each clone's
cached `origin` matches the declared repository, and each clone's own `HEAD`
resolves to a commit. The first reuse in a preparation then runs the native
`copilot plugin marketplace update NAME` before any installation; later plugins
of that marketplace in the same preparation do not repeat this routine refresh
(an old receipt that lacks its catalog can still run `update` separately). A
cache that fails verification, including one whose marker was never written, is
deleted with its marker and cloned again in place. If a native command against a
persisted cache fails or times out, or the clone's catalog is then rejected by
`_installed_metadata` (missing, ambiguous, linked or without owner metadata),
the preparation fails with that error and the cache and marker are removed on a
best-effort basis, ignoring cleanup errors; there is no fallback to stale or
unverified content. Other failures after the native commands, such as missing
plugin version metadata, fail the preparation without removing the cache. A
failure to resolve credentials, which happens before any native command starts,
does not touch the cache. The cache's checkout lock is held only around one
plugin's native commands, so other marketplaces and other worktrees' preparations
proceed concurrently; no lock spans the whole preparation, and a plugin already
satisfied by its receipt never enters the cache. If the shared location cannot be
opened or locked (for example a non-directory or linked path), that preparation
uses a temporary cache instead. If only the marker cannot be written after a
successful install, the install is kept and the next preparation discards and
clones that cache again.

After a successful preparation, any cache events are copied into a caller-supplied
`prepared_context["native_cache"]` as a list of `{"source", "status"}` entries,
with a `reason` for the degraded statuses; a failed preparation does not set it.
Statuses are `native-cache-reused` (a verified cache was reused and refreshed;
once per declaration per preparation), `native-cache-discarded` (reason: the
verification fault, such as `incomplete-or-foreign-cache`, `no-clone`,
`origin-mismatch`, `unresolvable-head` or `unreadable-cache`),
`native-cache-unavailable` (reason: the error that kept the shared location from
being used) and `native-cache-unverified` (reason: the marker was not written).
Statuses with a reason are also logged as warnings when they occur. The list
belongs to the prepared context, not to `diagnostics`. A declaration that is not
eligible for sharing, the first clone of a new shared cache and a plugin already
satisfied by its receipt produce no event; an unusable shared location that falls
back to a temporary cache reports `native-cache-unavailable`.

The acquisition-only `plugin_resolve.preparation.prepare_payload` entry reuses
that same per-source installer without calling repository registration, but not
the shared cache: its native cache remains the existing short-lived neutral
acquisition directory, which avoids deeply nested native Git cache paths on
Windows and is unchanged by the shared cache above. Its
caller supplies the staging root, cancellation check and owned process runner;
an optional authentication callback applies caller policy before credential
lookup, while the default retains standalone credential selection. The normal
venue preparation retains its existing default runner. A consumer
of an acquisition-only payload must carry its isolated `COPILOT_HOME` through
source resolution and native command-catalog emission rather than infer
provenance from its path or activate it in the target checkout.
An exceptional exit from the supplied owned runner retains its exact native
working directory and reports that path: unknown descendant settlement must
not trigger automatic cache removal. Normal completion cleans that temporary
directory.
On Windows the private installation home is
`copilot-venue-plugins/marketplaces/<full-source-definition-sha256>`; POSIX
retains the marketplace/installation subdirectories. The full digest still
distinguishes qualified plugin identity and the complete source declaration.
Normal preparation selects this shorter home without moving or deleting an
older nested footprint or changing the authored marketplace source. A valid
completed short home is reused on repeat. Windows preparation rejects a payload
working directory of 259 or more UTF-16 code units before installation or
registration, including on reuse: `CreateProcessW` cannot use it as
`lpCurrentDirectory` even when file access supports long paths. Use a shorter
checkout **and Git metadata** path, then retry normal preparation. The guard
measures only that payload directory in the per-checkout installation home,
which is not shared across worktrees; the shared native cache is a separate
location under the common Git directory that it does not measure. Its 16-digit
key, rather than the full digest, keeps that path short, and a native command
that fails there is reported and discards the cache like any other native
failure. This does not change OS long-path policy or resume installation-cell
migration.
The original structured marketplace declaration is written into
that private operation home's settings **before** acquisition. Native installation
therefore receives its complete source, including revision and location fields;
the engine does not reconstruct a URI or register one source and rewrite its
metadata afterward. The native `marketplaces/` cache supplies the installed
marketplace's catalog metadata and selected entry, using the same publication
normalization as local reflection (including removal of relocated `pluginRoot`).
Each immediate cached clone contributes only its existing native-priority
marketplace manifest; an alternative Claude catalog in the same clone is not a
second marketplace. Nested plugin/test catalogs and cache bookkeeping files are
not candidates. When several clone roots carry the same marketplace name, only
those whose cached `origin` matches the registered source remain candidates, and
a GitHub source then prefers the clone named with Copilot's native
`owner-repo` slug; the ignored stale copies are logged as
`stale_marketplace_cache`. Any remaining ambiguity still fails and names the
candidate directories, and
linked/escaping clone or manifest paths remain refused.
Marketplace ownership is not inferred from optional plugin authorship or a
GitHub account. The operation's installation receipt retains the actual catalog
and entry for cache hits, even after native cache eviction. The owning home's
structured marketplace definition must match the requested origin before any
cache reuse. Native commands run from a scoped private neutral working
directory outside the execution checkout, so its generated marketplace overlay
cannot shadow that installation authority. A matching old source-only receipt
and installed payload hydrate from the actual catalog without reinstalling.
If that catalog is unavailable, only the explicitly named
`copilot plugin marketplace update NAME` refreshes it. A partial install retains
its private declaration and retries installation. Mismatches and native failures
are explicit, never accepted by parsing an "already registered" error.
The target's own
enabled declarations join host selections, including target-native remote
marketplaces; unrelated host-global plugins do not. Installer success alone is
insufficient: each resulting payload must have the requested manifest identity.
No user-global registration or enablement is required by the launched agent.

For declared GitHub HTTPS marketplaces, native maintenance commands use
`plugin_resolve.plugin_auth.plugin_management_environment`. It obtains the
normal Git credential at the execution checkout, with a matching-host environment
token fallback, and overrides authentication only in the maintenance child's
environment. Credential lookup is bounded and non-interactive; its existing
stdlib supervisor owns and reaps helper descendants on completion, timeout or
cancellation. Explicit owner refusals are retained. The launched agent keeps its
original inference environment and saved login. Local and non-GitHub sources are unchanged, and no
Worktrees runtime is required.

Preparation publishes native-valid subset catalogs **only for reflected local
sources**, retaining marketplace owner metadata and each payload's version.
Git declarations remain the original Git objects in target settings; an installed
directory is availability evidence, never replacement acquisition authority.
Preparation atomically merges
`.github/copilot/settings.local.json` under a checkout lock. It preserves base
settings, unrelated keys, enabled native plugins and explicit local overrides.
An ownership receipt records entries created or previously owned by this
operation; explicit enablement and local payload-path overrides are not
overwritten. Operator authority is Copilot local > Copilot base > Claude local >
Claude base > host fallback, independently for enablement and marketplace
declarations. Unchanged receipt-owned generated values are projections, not
operator overrides. Base/Claude declarations are read fresh on every preparation
and rechecked under the registration lock; explicit `False` remains authoritative.
A target-native remote origin wins over a host snapshot with the same identity
in every supported layer and is acquired without converting its declaration to
a directory. Legacy unchanged owned directory projections with saved Git origins
migrate back to those original Git declarations; authored operator edits are
not migrated or overwritten. Native local catalogs are read directly in the
execution checkout instead of being copied into a second subset. Existing snapshots
are retained, so another launch does not invalidate a running child's paths.
Marketplace authority is reconciled once from the lock-entry operator snapshot,
not from values generated for an earlier plugin in the same transaction.
Before any catalog, ownership receipt or local-settings publication, every
effectively enabled source must have verified availability under that same lock, including operator
enablement added while installation was running. An unresolved new selection
fails the barrier without publishing partial state or undoing the operator's
edit. Explicitly disabled sources and unselected companion requirements do not
become new requirements; an already-resolvable native selection remains valid.
Active native origins also resolve newly enabled target plugins that are not
yet in the generated subset. Genuine operator-changed local paths remain
authoritative; unchanged base declarations are consulted behind owned projections.
Prepared target-local marketplace declarations are compared with the authored
lock-entry view before publication. A directory-origin change during installation
refuses the old payload rather than republishing its projection or silently
replanning.
Origin validation also covers every effectively enabled identity, including
previously disabled entries omitted from this preparation. An owned directory
projection cannot mask a newly authoritative base/Claude marketplace origin
merely because its old payload still resolves. Remote cache reuse must match
the source/definition-addressed installation home, completed source receipt,
owning-home registration and actual installed manifest. Direct authored local
directories remain usable; a projected local origin needs preparation evidence.
These checks only read existing state under the lock: they never install,
refresh or retry there. Disabled entries and inactive namespaces do not gain
new origin requirements. Refusal preserves prior publication and operator edits.

The local-only `resolve_repo_plugins` API deliberately still reports Git sources
as unresolved. Preparation validates those sources through their completed
private installation records and returns their actual directories for ACP.
This is not a claim that the productive child's home already has native
installation bookkeeping. Headed startup uses native repo-scoped activation
with the original Git declarations; its launch owner must withhold productive
task delivery until the required registered/enabled loadout is ready. Productive
HOME, authentication and preference authority are not switched by preparation.
The compiled readiness context includes manifest versions for local payloads,
but not for remote marketplace declarations. A floating Git declaration can
resolve to a newer version during independent native startup than the isolated
preparation cache contains. That cache's version is not a native activation pin;
the original origin, revision and location remain unchanged in target settings.
Known local marketplace roots and local payload versions remain strict readiness
expectations when native observation advertises them.

Reference-mode preparation can also reuse an existing native Git marketplace
cache when no user-global registration exists. A catalog name or legacy installed
manifest alone is insufficient. The actual clone must match the declared Git
origin, requested commit/ref and catalog location, have unchanged selected
catalog/payload content and required asset closure, and contain the uniquely
declared plugin. Selected ordinary files are hashed directly against their Git
blob identities in the requested commit; status alone cannot prove unchanged
bytes when the index has `assume-unchanged` or `skip-worktree` entries.
Every file in the reflected closure must have one of those verified ordinary
blobs; required files inside sibling submodules cannot inherit the parent
repository's proof and retain ordinary acquisition.
Committed ancestor entries are checked by depth without recursively scanning
unrelated trees, so a deleted required file below a Gitlink cannot disappear
from the proof. Payload roots excluded by reflection cannot qualify through
an empty archive.
On POSIX, the owner executable bit must also match the committed Git mode even
when `core.filemode` suppresses status reporting. Windows retains its native
non-POSIX mode semantics.
Checkout transformations that change those bytes retain ordinary acquisition.
The selected catalog and all higher-priority catalog locations participate in
the proof even when currently missing; deleted native catalogs cannot silently
select a fallback. Unselected lower-priority catalogs remain outside the proof.
The declared source path, including `pluginRoot`, and required
asset paths must have no symlink/reparse components; resolving a link to another
clean directory is not origin proof. Generic Git URLs match the configured
origin exactly; GitHub declarations retain transport-compatible repository
identity, including repository names ending in `.git`. Only network origins
qualify: filesystem and relative Git origins
retain ordinary acquisition rather than treating compatibility normalization as
exact filesystem identity. Unrelated clone changes are not scanned. Preparation returns
that qualified cache payload, not an unproven legacy installed copy, while
retaining the complete Git declaration in repository settings. Its commit and
filtered payload digest are rechecked under the publication lock; effectively
enabled sources are qualified again before any settings are written. Ambiguous
clones refuse. Missing or incompatible evidence follows ordinary isolated
installation; malformed/unreadable catalogs and invalid payload closures are
reported as ineligible cache candidates rather than blocking that fallback.
Git qualification probes keep their 30-second deadline; a probe timeout reports
an ineligible candidate and leaves ordinary acquisition available.
An inaccessible native-cache directory likewise reports unavailable inventory
without preventing ordinary installation.
That guard includes the initial cache-root directory check as well as enumeration.
Permission errors while inspecting or resolving an individual candidate are
reported as ineligible catalog evidence and do not abort that fallback.
Resolution loops also remain ineligible evidence on Python versions before
3.13, where `Path.resolve()` reports `RuntimeError` rather than `OSError`.
This applies to candidate roots, declared payload lookup and required assets.
Git filename output decodes losslessly with `surrogateescape`, so non-UTF-8
POSIX filenames do not abort the optional qualification path.
Catalog plugin entries must be objects and owner/location metadata must be valid.
Referenced sibling files and directories remain in the qualification path set
even when missing from the current tree, so deleted required assets cannot
disappear from the Git status check. Declared source spellings use the same
whitespace normalization as marketplace resolution, and every catalog/source
component must exist; only referenced assets may retain a missing suffix.
Copy mode and conflicting global
registrations retain ordinary acquisition.
This neither enables a plugin globally nor pins native startup to the cache's
manifest version. The execution owner's existing startup-readiness barrier
still gates task delivery.

Each complete preparation reads ownership and authored settings together under
the checkout lock. Publication prunes unchanged owned enablement observed in
that initial snapshot when absent from both this preparation's payloads and
authored settings. Owned additions or value changes published since the snapshot
are retained for overlapping preparations; a later complete preparation can
prune them. This is an observed-snapshot replacement horizon, not a lease or a
new retry protocol. Pruned entries are excluded from prospective resolution
rather than reintroduced from the old on-disk overlay. Operator-changed values
and authored `True`/`False` decisions survive. An authored enablement may use a
still-owned, contained catalog projection as payload availability when no
authored origin exists; generated enablement alone never authorizes retention.
Catalogs and immutable payload snapshots are not deleted by enablement pruning.
Malformed configuration and missing required payloads fail the launch barrier.
An explicit venue worktree is resolved by its provider using the native
`resolve --json --dry-run` execution plan before invoking the shared engine.
The engine operates only on the supplied checkout; it never discovers a
Worktrees executable or interprets a Worktrees listing.

Both CLI and ACP must establish their existing credential-relay channel, deploy
the normal auth helpers, and export the normal launch prelude before private
marketplace installation. A bare SSH `ConnectionManager` connection is not that
authenticated context. Remote Session Hosts run preparation only after the
relay protocol readiness check, retaining those same supervisors through
publication and child launch. Headed providers use the existing Owner/keeper
or foreground SSH reverse-forward; preparation does not create a second service.

Both CLI and ACP must await preparation. CLI consumes repository settings
without repeating those identities as external `--plugin-dir` entries, which
would load them twice. ACP additionally receives a directory flag for every
effective prepared/native plugin. Surviving-child reattachment does not repeat
preparation. Restricted containers do not receive this projection. Static SSH ACP
preparation uses this engine on the receiver, in the request mode described under
Same-filesystem preparation; elevated launch integration is separate work.

The isolated installation home, snapshots, locks and ownership receipt remain
inside the checkout's Git metadata (including linked-worktree metadata), and the
shared native cache inside the repository's common Git directory, not
the tracked product tree. Only the required `settings.local.json` is published
in the checkout, with a normal Git-local exclude entry rather than a tracked
`.gitignore` change. Explicit target-local choices override host enable/disable
requests. An out-of-selection or disabled companion is reported explicitly,
with its qualified identity and the need for a caller-supplied execution owner.
That owner can be an external host: a manifest dependency does not imply that
the companion must run in this agent, and absence alone is not a launch failure.
The engine neither assumes that host authority is available nor silently
enables the companion. Missing explicitly selected payloads and failed selected
copies/installations still block launch.

Direct `prepare` callers can collect these diagnostics through its optional
`diagnostics` list; otherwise they are logged. Script transports carry them
alongside the prepared-directory result, and provider adapters log them without
turning them into additional plugin directories.

## Same-filesystem preparation

`build_plan(..., local_mode="reference")` emits explicit `reference` records
with a marketplace root, payload, and absolute directory declaration. The
matching `prepare` request must opt into `"local_mode": "reference"` too.
These are not copy-mode `local_path` fields with relaxed containment:
registration revalidates each direct reference against its source catalog
and publishes only target settings/ownership. It never writes a generated
catalog into the referenced marketplace or snapshots the payload. Receipts
identify reference registrations explicitly for repeat owned-projection
recovery. Native operator origins, disablement, locking, atomic publication
and effective-selection checks remain the same. Copy mode is the default when a
request omits `local_mode`. Bridge's local-checkout preparation and its static
SSH ACP preparation set `"local_mode": "reference"`. For SSH the controller still
builds the plan in copy mode, so reflected controller payloads are unpacked from
their archives; only the receiver resolves in reference mode. For a remote
marketplace declaration it first looks for a usable installed plugin or native
Git cache in its own user home and otherwise installs as before. That lookup
checks that the registered declaration equals the requested one and that the
installed directory has the requested plugin name and marketplace; a matching
registration does not prove the installed revision. A corrupt installed
identity, or an item with no declaration whose plugin is not installed, fails
preparation instead of falling back. Bridge's script-transport venue
preparation, the codespace and container preparations, and agent-ssh's headed
CLI preparation send no `local_mode` and keep copy mode.

When controller and native selections use the same marketplace name but
different physical catalogs, native registration stays unchanged. Controller
references use a deterministic operation-owned `<marketplace>-venue-<digest>`
registration with `source.manifestName` identifying the original catalog.
The receipt's `pluginIdentities` maps logical selections to projected qualified
identities; preparation returns logical keys for ACP. Mapping alone never
selects a plugin. Original logical disablement and explicit alias disablement
are honored; contradictory explicit alias enablement and logical disablement
fail without overwriting the operator's edit. Explicit alias-origin edits are
replanned against that authored catalog. Unselected unchanged owned aliases
are pruned, while operator-edited entries remain intact.

Reference mode also preserves installed-only ACP fallback when no marketplace
origin is declared. It validates the qualified payload beneath the child-selected
`COPILOT_HOME/installed-plugins`, and validates registrations and catalogs when
available using the selected cache environment. Absent optional catalog metadata
does not invalidate a previously usable manifest-only ACP payload. This path
neither invents a remote origin nor invokes installation, copies payloads, or
writes source catalogs. Repository-local enablement is still published, and ACP
receives the existing directory. A manifest-only manual inventory is **not**
proof of settings-only native CLI discovery: it remains ACP-only unless the
native owner has a declared marketplace and can confirm the registered loadout.
The selected home's `settings.json` directory declarations are a fallback after
repository/controller authority: a valid registered local catalog resolves its
live original payload even without an installed copy. That grounded catalog can
be registered directly in repository-local settings. Its home provenance is
retained in `inventorySources` so a later launch under a different child home
does not mistake an old generated projection for current inventory authority.

`prepare(..., environment=child_env)` passes that environment to Git and the
isolated native installer after removing Git selectors. Omission retains the
ambient-environment contract; a supplied mapping is the complete child
environment, not an overlay onto the daemon. Git queries and ownership
discovery resolve the Git executable through that execution environment too,
including Windows quotes, `PATHEXT` and relative entries, rather than borrowing
the daemon's executable search path. `check_cancelled` may stop preparation between
bounded operations and before publication; callers using a worker thread must
await its quiescence rather than abandon it.

Relative and empty `PATH` entries are anchored in a copied preparation
environment to the original requested execution directory, even when Git
discovery identifies a repository root above it. The productive environment and
process cwd are not changed. Native installer executable lookup also uses that
execution context before entering the private neutral install directory; default
commands honor `COPILOT_PATH`, while an explicit command prefix retains priority.
Windows lookup uses the child `PATHEXT` and current-directory policy, and selected
batch commands use the existing `COMSPEC` contract. A reserved per-child
environment value transports the literal batch path through one expansion,
avoiding quote stripping and re-expansion of spaces, `&`, `%` or `!` in that
path; it is not a user configuration or another launcher. A missing installer fails
only when installation or refresh actually requires it, not for local-only
preparation or verified cache reuse.

## Target-owned absolute local sources

`build_plan(..., target_checkout=actual_checkout)` can recognize an authored
absolute local marketplace belonging to the same Git common repository. It
records `target_relative: {repository, marketplace_relative}` instead of copying
or pinning the producer's anchor. The receiver validates that binding, resolves
the catalog in its actual execution checkout and publishes a relative local
declaration such as `"path": "./.ai"`. Plugin paths come from that target catalog.
Native operator origins and disablement remain authoritative.

The authored-absolute bit is captured before path normalization. Relative
authored paths and unrelated worktree references do not acquire this exception.
Escapes, linked target paths and nested-repository confusion are rejected.
For a cross-world producer, `target_repository` plus `target_source_roots` may
be supplied only from an existing exact registered/provider repository binding;
basename or remote-URL equality alone is insufficient. The receiver never opens
a producer-only absolute path. Producers without such a binding cannot claim
automatic target-owned relocation.

Trusted Codespace and container producers use explicit repository-registry
bindings for this annotation; Bridge retains the binding when composing provider
and related selections. Registry aliases and declared repository identities
identify registered source roots, not arbitrary checkouts with a matching remote
or basename. Providers query the registry through their existing attributable
Worktrees command boundary, without importing its sibling Python runtime.
Incomplete or unsupported strict inventory is refused rather than replaced by
fallback checkout discovery. Git common-repository checks then establish
membership. Registered bare source anchors are supported without treating a
nested repository as part of its parent. The receiver still requires an actual
execution checkout.
Relative local sources and Git-only selections do not trigger ownership lookup.

Child-inventory settings accept the existing bounded leading-`//` comment-header
convention used by activation readers. This is read-only compatibility, not a
claim of a general JSONC parser; other malformed settings still fail explicitly.

## Explicit missing-local selections

A selection mapping accepts `allow_missing: true` alongside `source` and
`enable` (both booleans are strict; `allow_missing` defaults to false).
For example, `{source: retired@example-local, enable: true, allow_missing: true}`
permits preparation to omit only that absent entry from its target-declared local
marketplace, with a warning. A present entry stages normally, respecting target
disablement and install-only selection. Other missing plugins remain fatal.

The exception does not authorize acquisition from another marketplace, changing
authored settings, or ignoring a malformed catalog, a declared-but-invalid
payload, source identity, content proof or a dependency on the omitted source.
Absence is checked again under the registration lock before publication.
An unchanged operation-owned marketplace override is retired when it would
mask the target's current local declaration; authored preferences are preserved.
The permission is request-scoped and is never persisted as a target preference.
Native and legacy settings use the existing native-last, last-per-key precedence.

Structured CLI transport uses `--stage-plugin-spec '<JSON selection>'` only for
this opt-in; ordinary and install-only selections retain their existing flags.
An older CLI rejects the new argument rather than silently dropping the policy.
The Codespaces planning command and SSH launch parser accept the same structured
selection, including before strict producer planning.
Remote streamed preparation carries its matching shared implementation, so it
does not depend on an installed receiver's schema version. Local native requests
retain their existing version and digest the full plan; older preparation code
cannot honor the omission and still fails on the missing target-enabled source.
Privileged ACP retains version 1: the authenticated context binds the controller
directory, and the actual elevated receiver reads its related selections and
revalidates preparation against its own allocated checkout. This does not grant
elevation, change context ownership, or attest to running-peer support.

## Type checking

From the repository root, `python tools/typecheck.py lib-plugin-resolve --strict`
checks the canonical library, tests and installer fixtures for the declared Linux
and Windows analysis targets. See `docs/python-typechecking.md` for checker
preparation and admission policy; static platform analysis is not native execution.
JSON manifests, preparation plans and registration documents retain explicit
dynamic value boundaries, while paths, subprocess results and cancellation
callbacks have concrete contracts. Runtime validation and source ownership rules
are unchanged.

## Sources

- Copilot CLI: docs.github.com/.../customize-copilot/plugins-marketplace
- Claude Code: code.claude.com/docs/en/plugin-marketplaces

## Git and fresh user environments

`plugin_resolve.git.resolve_git(explicit=None, env=None)` returns an absolute
executable without launching a command. An explicit argument or
`AGENT_GIT_EXECUTABLE` wins; invalid explicit selection fails without choosing
another installation. Process PATH precedes Windows fresh user/system PATH and
Git for Windows installation/App Paths registry metadata. Portable/nondefault
locations need no fixed ProgramFiles guess.

An unset PATH retains the OS default search; an explicitly empty PATH is not
silently treated as unset. A launching process may carry its discovered absolute
Git in `AGENT_GIT_DISCOVERED_EXECUTABLE` rather than forwarding stale PATH. This
is a soft hint, subordinate to explicit configuration: once it disappears,
normal discovery resumes instead of creating an unintended permanent pin.

Only successful discovery is cached, with existence checked before reuse.
Absence is not permanently cached. Discovery never retries a command after
launch races, missing child CWD, timeout or unknown outcome. A deleted caller
CWD does not prevent absolute selection with a valid child CWD.

`plugin_resolve.environment.fresh_user_environment(overrides=...)` reads the
Windows OS user environment with `CreateEnvironmentBlock`, releases its native
resources and returns a new dictionary. POSIX retains process inheritance.
Selected overrides are case-insensitive on Windows; do not overlay stale PATH.
The application still owns runtime selectors, credential/session scrubbing and
preserving an enclosing isolated test environment. Path-valued overrides must
be anchored before a child changes CWD.
