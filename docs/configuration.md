# Configuration — In the Repo vs On the Machine

Read [installation](installation.md) for payload/runtime readiness and
[adoption](adoption.md) for integration choices. This page maps ownership and
locations; it is not a second schema or command reference.

For the interactive setup flow, read the illustrated
[Configuration workbench walkthrough](configuration-workbench.md).

For a reusable harness with separately bound private state, read
[Harness and knowledge repositories](harness-and-knowledge.md). It explains
knowledge grafting, the four configuration tiers and the authority boundaries;
each plugin's reference owns its actual files, schema and precedence.

Every piece of configuration in this suite lives in one of two homes, and picking
the right one is the whole game:

- **In the owning repo** — committed and available to that repo's authorized
  readers. It *travels with that repo*. A reusable harness carries shared
  conventions; its bound private knowledge repo can carry adopter preferences
  and topology without making them part of the shared harness.
- **Machine-local / user-global** — under `~/.copilot-extensions/` (primary
  new application footprint: `install-footprint`, `registry/`, `apps/<app>/`,
  `promoted-footprint-override.json`, `maintenance.json`, `killswitches.yaml`),
  `~/.copilot/` (strictly Copilot CLI settings/state only — zero non-Copilot
  files), shared Worktrees provider registrations
  (`~/.agent-worktrees/control-plane-providers.d/`), and legacy `~/.agent-*` /
  `~/.{project}` roots on unmigrated machines. **Per-user and per-machine**,
  and **never committed**. Holds secrets, absolute paths, machine identity, and
  personal preferences.

This split is not arbitrary — it follows the
[install-vs-adopt boundary](patterns/install-vs-adopt-boundary.md): **`install` /
`update` only ever touch machine-local state** (and may migrate its *schema*),
while **`register` / `adopt` is an explicit integration boundary whose exact
write scope is plugin-specific**. Some adoption commands bootstrap repository
configuration; others only project already-published repository state into
machine-local configuration.

`agent-bridge config adopt` is in the second category: it reads topology from a
repository and writes `~/.agent-bridge/config.yaml`. It does not edit the
repository. Change repository topology in a worktree, publish it through that
repository's contribution flow, deploy/sync the canonical checkout, and only
then re-run adoption when the machine-local projection needs refreshing.

## The rule

| | In the repo | Machine-local / user-global |
|---|-------------|------------------------------|
| **Put here** | Settings safe for the **owning repo's audience** — shared harness conventions or private knowledge preferences, plugin selection, workflow and topology | Local paths, runtime identity, credentials and host-specific overrides; repeatable non-secret preferences may instead belong in private knowledge configuration |
| **Written by** | You or a repo-bootstrap command, through the repository's normal contribution flow | `install` / `update`, machine-local `register` / `adopt` commands, and you per machine |
| **Committed?** | **Yes** | **No** (git-ignored / outside the tree) |
| **Applies to** | Selected contexts that use this repository's configuration | Only this user on this machine and, for exact overrides, the selected repository |

> **Configuration is not authority:** committed workflow configuration expresses
> repository-owned policy; it does not prove that its current reader may change
> or bypass it. Keep personal choices for a repository you merely contribute to
> in the supported private or machine-local preference scope. Follow the owning
> repository's contribution flow for shared changes. `install`/`update` never
> rewrite repository policy or grant repository ownership.

## The map

### Agent plugin references

For module development, [agent-modules](../plugins/agent-modules/README.md)
uses `<repo>/.copilot-extensions/modules/config.yaml` (namespace `modules`,
not `agent-modules`). Enabling the guidance does not create this file.

These owner references define accepted fields, defaults, aliases, precedence
and application boundaries. Companion declarations are configuration too:
requirement packages and worker identities must not be confused with generated
installation receipts or live registrations.

| Plugin | Detailed configuration owner | Separate authority or state boundary |
|--------|------------------------------|--------------------------------------|
| agent-worktrees | [Configuration reference](../plugins/agent-worktrees/docs/config-reference.md) | Repository hosting/publication policy, registration and worktree custody |
| agent-pull-requests | [Configuration and delegated policy](../plugins/agent-pull-requests/docs/configuration.md) | Worktrees owns target/provider policy; watch/review records are state |
| agent-logger | [Configuration reference](../plugins/agent-logger/docs/config-reference.md) | Logging/sync opt-in, private sources/sinks and scheduled-process ownership |
| agent-index | [Configuration reference](../plugins/agent-index/docs/configuration.md) | Installation role, index readiness and authorized corpus access |
| agent-conduct-guidance | [Payload configuration and operational state](../plugins/agent-conduct-guidance/docs/configuration.md) | No preference schema; the maintenance notice is operational state |
| agent-machines | [Requirement package configuration](../plugins/agent-machines/docs/configuration.md) | Resource authority, installation admission and explicit application |
| agent-ssh | [Mesh and transport configuration](../plugins/agent-ssh/docs/configuration.md) | Logical execution identity, transport admission and credentials |
| agent-bridge | [Configuration reference](../plugins/agent-bridge/docs/configuration.md), [machine profiles](../plugins/agent-bridge/docs/machine-config.md) | Adopted profile, selected execution target and service/resource custody |
| agent-mcp | [Bridge configuration](../plugins/agent-mcp/docs/configuration.md) | Credential provider, backend/tool scope and subprocess custody |
| agent-vault | [Selection and configuration](../plugins/agent-vault/docs/configuration.md) | Vault contents, database/credential ownership and runtime rendezvous |
| agent-remote-driver | [Configuration versus descriptors](../plugins/agent-remote-driver/docs/configuration.md) | Session descriptors and tokens are generated state, not a preference schema |
| agent-containers | [Fleet configuration](../plugins/agent-containers/docs/configuration.md) | Security profile, credential relay and current container ownership |
| agent-codespaces | [Repository and provisioning configuration](../plugins/agent-codespaces/docs/configuration.md) | Credential sources, adoption and venue acquisition |
| agent-dispatch | [Coordinator, registrar and identity configuration](../plugins/agent-dispatch/docs/configuration.md) | Task authority, supervisor registrations and live claims |

### Logical machines and physical hosts

Machine and SSH ownership belongs to `agent-machines`, `agent-ssh`, and their
shared `machine-transport` model. A legacy Windows/WSL topology entry is projected
read-only into two independently addressable logical machines: `<base>` and
`<base>-wsl`. Explicit execution-space keys and exact SSH profile aliases remain
unchanged. Key/profile collisions require topology repair, never first-match
selection. `physical_host` associates the machines for presentation, not
shared registrations, settings, tasks, sessions, or writable ownership.

Agent Worktrees, Agent Bridge, and Worktree Manager consume the same projection.
Known-platform local detection can select a projected legacy sibling without
rewriting machine configuration; explicit scoped selections retain their
platform safety gates. Historical records are not migrated or relabeled:
ambiguous or cross-space mutation still refuses. Worktree Manager shows the
physical host's Win/WSL labels while retaining separate logical source/target
keys. Peer addresses keep `live:<machine>:<project>:<worktree>`; WSL changes the
machine key, not the address grammar.

### In-repo (committed)

| File | Purpose | Written by |
|------|---------|-----------|
| `.github/copilot/settings.json` | Which plugins the repo enables + the marketplace (`enabledPlugins`, `extraKnownMarketplaces`) | `customizing-copilot:installing-plugins` skill / normal repo edit |
| `<repo>/.copilot-extensions/agent-worktrees/config.yaml` | The repo's own worktree settings — PR mode (`pr:`), workflow, defaults shared by every machine. Legacy `<repo>/.agent-worktrees/config.yaml` and `<repo>/.agent-worktrees.yaml` remain readable. Explicit marketplace-specific overrides live under `.copilot-extensions/agent-worktrees/marketplaces/<marketplace-id>/config.yaml`. | agent-worktrees repo bootstrap / normal repo edit |
| `<repo>/.agent-logger.yaml` (or documented aliases) | Shared session-log location, naming/template, and optional writer voice seams | agent-logger repo setup / normal repo edit |
| `<repo>/.copilot-extensions/agent-worktrees/related.yaml` | The related-repo index (role, locus, delegate, ownership, audience, ai_attribution) from this repo's POV, with narrative docs under `.copilot-extensions/agent-worktrees/related/`. Legacy `.agent-worktrees/related.yaml` remains readable. Explicit marketplace-specific overrides live under `.copilot-extensions/agent-worktrees/marketplaces/<marketplace-id>/related.yaml`. | `related add` |
| `machines.yaml` | SSH machine topology the mesh plugins read (control repo) | normal repo edit; agent-bridge adoption only reads it |
| `<repo>/.copilot-extensions/agent-bridge/config.yaml` | Repo-owned multi-machine spawn defaults (`default_copilot_args`, `default_env`) for rosters derived from that repo's `machines.yaml`. Legacy `<repo>/.agent-bridge/config.yaml` remains readable. Explicit marketplace-specific overrides live under `.copilot-extensions/agent-bridge/marketplaces/<marketplace-id>/config.yaml`. | normal repo edit |
| `<repo>/.copilot-extensions/agent-codespaces/config.yaml` | **Supplementary** Codespace overrides + credential-relay policy (control repo). Most repos need none — machine defaults, `/workspaces/<basename>`, and the git-credential relay are convention-derived. Legacy `.agent-codespaces/config.yaml` and repo-root `codespaces.yaml` remain readable (relocate with `config migrate`). Explicit marketplace-specific overrides live under `.copilot-extensions/agent-codespaces/marketplaces/<marketplace-id>/config.yaml`. | `codespaces-setup` |
| `<repo>/.copilot-extensions/agent-dispatch/registrar/` · `identities/` | Repo-owned declarative supervisor registrations and reusable worker identities. Legacy `.agent-dispatch/registrar/` and `.agent-dispatch/identities/` remain readable. Explicit marketplace-specific overrides live under `.copilot-extensions/agent-dispatch/marketplaces/<marketplace-id>/...`. | normal repo edit / `agent-dispatch ... setup` |
| `<repo>/.copilot-extensions/agent-index/config.yaml` | Repo-owned indexer designation and corpus scopes. Legacy `<repo>/.agent-index/config.yaml` remains readable. Explicit marketplace-specific overrides live under `.copilot-extensions/agent-index/marketplaces/<marketplace-id>/config.yaml`. | `agent-index setup` / normal repo edit |
| `<repo>/.copilot-extensions/agent-machines/` | Repo-owned requirement packages under `all/` and `machines/<machine>/`. Legacy `.agent-machines/` remains readable; the retired `.github/machine-state/` is not read (`agent-machines migrate` moves it). Explicit marketplace-specific overlays live under `.copilot-extensions/agent-machines/marketplaces/<marketplace-id>/`. | normal repo edit / `agent-machines migrate` |
| `<repo>/.copilot-extensions/agent-containers/containers.yaml` | Container fleet defaults (control repo). Legacy `<repo>/containers.yaml` remains readable. Fleets shipped by active plugins (`containersConfig` in `plugin.json`) merge beneath it per fleet and per key; an empty fleet entry removes a plugin-shipped fleet. | `containers-fleet` |
| `<repo>/.copilot-extensions/agent-mcp/agents/<name>.mcp.yaml` | A **repo-scoped** agent-mcp bridge config. The deprecated `.github/agents/<name>.mcp.yaml` is still read, with a notice, when the new file is absent. | you (per the `agent-mcp:agent-mcp` skill) |
| `<repo>/.copilot-extensions/ai-attribution/config.conf` · `config.json` | Repository attribution defaults (`config.conf`) and signature/comment profile (`config.json`). The deprecated `.github/ai-attribution.conf` and `.github/ai-attribution.json` are still read, with a notice, when the new file is absent. | `ai-attribution-setup` / normal repo edit |
| `<repo>/.context-handoff/config.yaml` | Optional repository-owned context-handoff policy (`mode`, percent or absolute-token thresholds). Merges per key over the user-global `~/.context-handoff/config.yaml` defaults. | context-handoff repo setup / normal repo edit |
| `<repo>/.copilot-extensions/efforts/config.json` | Exact repository adoption marker for required effort-backed planning (`version: 1`, `enforcement: required`) | `efforts:efforts-setup` / normal repo edit |
| `tools/setup/setup.{ps1,sh}` | The session setup script run before Copilot launches | `create-setup-script` |

### Machine-local / user-global (never committed)

On the **new application footprint** (`~/.copilot-extensions/install-footprint`
= `new`), managed runtime configuration and durable state live under
`~/.copilot-extensions/apps/<app>/` (outside immutable `versions/<slot>/`
directories). On unmigrated **legacy-footprint** machines, the legacy
`~/.agent-*` and `~/.{project}` roots remain in use until migrated via
[footprint migration](footprint-migration.md).

| File | Purpose | Written by |
|------|---------|-----------|
| `~/.copilot/settings.json` | Per-user Copilot CLI settings and user-global plugin activation, including session extensions (no non-Copilot files belong under `~/.copilot/`) | you |
| `<checkout>/.github/copilot/settings.local.json` | Pure-schema, untracked, git-excluded (`.git/info/exclude`) marketplace directory overlay from a promoted-footprint override or [local marketplace redirect](local-marketplace-redirection.md) | `agent-worktrees refresh-promoted-overlays` / session preparation |
| `~/.copilot-extensions/install-footprint` | User-wide application footprint selector: `new` selects `~/.copilot-extensions/apps/<app>/` ([new bootstrap](new-footprint-bootstrap.md)); missing or `legacy` keeps the legacy `~/.<app>/` footprint | you, `bootstrap.{sh,ps1} --force-new-footprint`, or `worktree-manager footprint migrate` |
| `~/.copilot-extensions/promoted-footprint-override.json` | Optional persistent machine-local promoted-footprint override (`schema: "copilot-extensions.promoted-footprint-override"`, `version: 1`, `path: "<abs-root>"`); lower precedence than bootstrap `--promoted-footprint` / `-PromotedFootprint` and `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` | you / local promotion workflow |
| `~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json` | External ownership ledger for pure-schema `settings.local.json` overlays across managed checkouts | `agent-worktrees` |
| `~/.copilot-extensions/local-marketplaces.d/<id>.json` | Machine-local [installed marketplace registration](local-marketplace-redirection.md#register-an-installed-marketplace) | installer |
| `<checkout>/.copilot-extensions/agent-worktrees/marketplace-redirects.yaml` | Portable [redirect policy](local-marketplace-redirection.md#opt-in-from-a-project-or-knowledge-repository) for the checkout | repository owner |
| `~/.copilot-extensions/registry/` | New-footprint suite registry (`config.yaml`, `repos.yaml`, `projects.yaml`, `footprint.json`) | `install/new-footprint/bootstrap.{sh,ps1}`, `repos` / `register`, `worktree-manager footprint migrate` |
| `~/.copilot-extensions/apps/<app>/` | New-footprint application home (`versions/<slot>/.venv`, `current-version`, durable `state/` and config outside slots) | `install/new-footprint/bootstrap.{sh,ps1}`, `<repo> update`, `worktree-manager footprint migrate` |
| `~/.agent-worktrees/control-plane-providers.d/` | Machine-global provider discovery manifests (remains in place across both new and legacy footprints, alongside `accounts.yaml`) | Manager / application setup |
| `~/.copilot-extensions/maintenance` + `maintenance.json` | Existence gate plus strict ownership sidecar that quiesces new plugin activity during user-wide maintenance or footprint migration | maintenance / migration command or you |
| `~/.copilot-extensions/killswitches.yaml` | `<1s` subsystem and GUID revertibility table (alongside `CE_KILLSWITCH` / `CE_BREAKGLASS=1`) | you |
| `~/.copilot-extensions/footprint-migration/` | Legacy-to-new migration journals and rollback evidence | `worktree-manager footprint migrate` |
| `<manager-configuration-root>/config.toml` | Manager-owned configuration (`~/.copilot-extensions/apps/worktree-manager/config.toml` on new footprint; `~/.worktree-manager/config.toml` on legacy); includes `[ahp]`, `[restart_recovery]`, `[maintenance]`, and optional `[repository_suite]` association ([fresh-source-recovery](fresh-source-recovery.md#association-adapter-receiving-contract)). Semantic `[[model_slots]]` and `[role_models]` live strictly in the consumer harness at `<repo>/.copilot-extensions/worktree-manager/model-slots.toml` | Existing Manager configuration owner; consumer harness for `model-slots.toml` |
| `~/.copilot-extensions/registry/config.yaml` (legacy: `~/.agent-worktrees/config.yaml`) | Machine-wide defaults: `srcroot`, `machine`, `platform`, `copilot_profiles` | `install` / `register` |
| `~/.copilot-extensions/registry/repos.yaml` · `projects.yaml` (legacy: `~/.agent-worktrees/`) | The repos registry + adopted-projects registry (checkout paths, class) | `repos` / `register` |
| `~/.{project}/config.yaml` | Per-machine overrides + the adapter that makes a *foreign* repo compatible | `register` (machine wiring) |
| `~/.agent-bridge/config.yaml` · `auth.yaml` (legacy root; `apps/agent-bridge/` on new footprint) | Bridge service config + bearer token (**secret**) | `install`, `agent-bridge config adopt`, and the service |
| `~/.agent-logger/config.yaml` (legacy root; `apps/agent-logger/` on new footprint) | Session-logging config (store dir, sync target) | `install` / you |
| `~/.context-handoff/config.yaml` | User-global default context-handoff policy for payload-only sessions (lower priority than a repo's `.context-handoff/config.yaml`) | you |
| `~/.agent-mcp/bridges/<name>` (legacy root; `apps/agent-mcp/` on new footprint) | A **personal / cross-repo** agent-mcp bridge config | you (per the `agent-mcp:agent-mcp` skill) |
| `~/.copilot-extensions/installation-mode.json` (retired) | Historical marketplace-cell opt-in flag; marketplace installation cells are a [retired paradigm](COMPATIBILITY.md#2-explicitly-retired-paradigms-do-not-extend-or-re-introduce) (do not enable for new setups) | historical / migration only |

The table is an ownership map, not a requirement to create every file.
Resolve actual runtime roots and command paths from the active footprint
(`~/.copilot-extensions/install-footprint`) and the selected owner's
configuration rather than hardcoding legacy `~/.agent-*` paths. See
[agent-facing invocation](architecture.md#agent-facing-invocation-and-command-glossaries).

Plugin payloads can be activated through trusted repository settings, while
the current session-extension loader uses user-level enablement and persisted
install state without merging repository settings. Installed inventory,
repository trust, and activation are separate authorities; ordinary plugin
loading does not require experimental mode. Follow
[the installation owner's scope contract](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md).
The separately documented session-extension path also requires the user-global
`experimental` setting; see [installation](installation.md#load-the-marketplace-payload)
and the [install contract](install-contract.md). Do not apply that extension
prerequisite to every ordinary plugin payload.

### Marketplace installation cells

> **Retired for new adoption:** per
> [COMPATIBILITY.md](COMPATIBILITY.md#2-explicitly-retired-paradigms-do-not-extend-or-re-introduce),
> multi-marketplace installation cells (`~/.copilot-extensions/marketplaces/<marketplace-id>/`)
> are retired in favor of one active `~/.copilot-extensions/apps/<app>/`
> footprint per OS user account (with `$COPILOT_EXTENSIONS_HOME` available for
> isolated clean-room testing). The summary below is retained only for
> diagnosing or migrating pre-existing cell-mode installations.

The target machine-local contract qualifies plugin-owned configuration and
state by globally distinguishing marketplace provenance:

```text
~/.copilot-extensions/
  marketplaces/<marketplace-id>/
    namespace.json
    plugins/<plugin-id>/{install.json,state,run,logs,...}
    repos/<stable-repo-id>/<plugin-id>/...
```

Namespaced placement is not enabled merely because a plugin understands cells.
The OS-profile-pinned
`~/.copilot-extensions/installation-mode.json` flag is default-off and may
enable cells globally or for an exact source-derived marketplace/plugin. It is
resolved independently of ordinary `HOME` and durable-home overrides; repository
`.copilot-extensions/` is never searched for this policy. Policy expresses
desired mode; `<cell>/plugins/<plugin-id>/installation-activation.json` records
the actual authoritative root after safe first install or migration. Existing
unattributed legacy state therefore remains legacy and reports
`migration-required` until explicitly migrated. Removing the flag from an
active cell reports `deactivation-required` rather than switching roots.

The maintenance marker is orthogonal: it suppresses new hooks, reconciliation,
provisioning, service ensure/start, scheduled work, and dispatch while leaving
read-only status/doctor available. A plugin-scoped marker and sidecar may live
beside that plugin's cell state. The stable policy, activation, legacy
tombstone, maintenance, and effective-mode contracts are defined by the
[Install Contract](install-contract.md#installation-mode-governance).

Committed repository policy remains distribution-neutral. New plugin-owned
repository configuration converges on
`<repo>/.copilot-extensions/<plugin-id>/...`; a marketplace-specific overlay is
an explicit adoption decision, never an install-time fork of ordinary committed
configuration. `install` and `update` continue to leave committed repository
configuration untouched.

Machine-local project adoption belongs to the adopting cell and uses stable
repository identity rather than basename alone. Two cells may adopt the same
repository without sharing registry, worktree, session, lease, or generated
invocation state. A singleton committed integration surface must carry
attributable ownership or use an intentionally composable format.

For agent-codespaces specifically, namespaced adoption writes a per-repository
receipt under
`~/.copilot-extensions/marketplaces/<marketplace-id>/repos/<stable-repo-id>/agent-codespaces/adoption.json`
and resolves the live checkout by stable remote identity. The legacy
`~/.agent-codespaces/adopted-repos.yaml` manifest remains the bounded fallback
while a repo has not yet been adopted into the active installation cell.

The `~/.agent-*` and `~/.{project}` rows above document the current legacy
layout during migration. New-first, legacy-fallback readers may preserve a
bounded compatibility window, but install/update never claims or merges
unqualified state automatically. See
[marketplace-installation-cells](patterns/marketplace-installation-cells.md).

## Two things that trip people up

- **The same capability has both an in-repo and a user-global slot.** `agent-mcp`
  is the clearest case: a **repo-scoped** MCP bridge belongs in
  `.copilot-extensions/agent-mcp/agents/<name>.mcp.yaml` (committed, shared with the repo); a
  **personal / cross-repo** one belongs in `~/.agent-mcp/bridges/<name>`
  (machine-local). Same file format, different home, chosen by *who the config is
  for*. The plugin-enable split is analogous: repo-scoped `enabledPlugins` in
  `.github/copilot/settings.json` vs personal ones in `~/.copilot/settings.json`.
- **Layering, not either/or (agent-worktrees).** agent-worktrees actually merges
  **three** tiers per key — machine-local `~/.{project}/config.yaml` (highest) >
  in-repo `<anchor>/.copilot-extensions/agent-worktrees/config.yaml` > global
  `~/.agent-worktrees/config.yaml` (lowest). A repo designed for this system needs
  **no** machine-local file; you add one only to *override* on a specific machine
  or to adapt a foreign repo. Full precedence rules:
  [agent-worktrees config-reference § Config sources](../plugins/agent-worktrees/docs/config-reference.md#config-sources-layered).

## Repository-owned agent exposure

A source repository can explicitly refuse suite-managed authoring agents without
giving up source worktree, editing, test or PR operations from another harness:

```yaml
# .copilot-extensions/agent-worktrees/config.yaml
expose_agent: false
```

This is a negative eligibility policy, not an ordinary machine-overridable
preference. Managed adoption and authoring callers read the actual execution
checkout, and receiving launch boundaries read it again before effects. A stale
project registration, cached launch plan or explicit target cannot override the
repository denial. Direct repository checks assume a possible agent unless the
repository opts out: missing policy or `true` means no repository veto, not
independent adoption or launch authority. Existing machine-local restrictions
remain independent.

Discovery catalogs have a different default. `repos.yaml` and `related.yaml`
entries must explicitly opt in to declaring an agent; merely registering or
relating a source repository does not advertise one. `projects.yaml` contains
projects intended to launch Copilot and use Worktree Manager, not every
worktree-class source repository. Catalog opt-in cannot override a repository
veto. Source-only related repositories need neither project adoption nor an
agent declaration.

The canonical file takes precedence over the supported legacy aliases listed
above. Only the selected marketplace's repository overlay participates. It can
add a denial but cannot weaken the base repository's denial. `expose_agent` must
be a boolean when present; malformed or unreadable required policy refuses
visibly instead of permitting a launch. Unlike ordinary config preferences,
hosting eligibility is not read through a permissive malformed-file fallback.

The shared [repository-policy resolver](../libs/repository-policy/README.md)
owns these parsing and provenance semantics. It does not mutate registration or
existing session state. A policy change does not terminate existing sessions or
erase history, claims or tracking. Externally hosted Copilot Code Review remains
outside managed authoring launch; merely carrying review-agent instructions does
not permit hosting, and a caller-supplied review purpose cannot bypass denial.

## See also

- [Adopter documentation index](README.md) and [reference index](reference-index.md).

- [Pattern: install-vs-adopt-boundary](patterns/install-vs-adopt-boundary.md) —
  which lifecycle verb may write what (the rule this page rests on).
- [Vision: plugin-services](../visions/plugin-services/README.md) —
  §`install-adopt-boundary` / §`install-leaves-repos-unaltered`.
- [Install Contract](install-contract.md) — the machine-local runtime deploy +
  schema-migration contract `install`/`update` honor.
- [Pattern: marketplace-installation-cells](patterns/marketplace-installation-cells.md)
  — how globally distinguishing provenance owns machine-local runtime,
  configuration, adoption state, and lifecycle artifacts.
- [Architecture § The control-harness repo](architecture.md#the-control-harness-repo)
  — how a control repo's committed config feeds the mesh plugins.
- [agent-worktrees Configuration Reference](../plugins/agent-worktrees/docs/config-reference.md)
  — every agent-worktrees key and the in-repo overlay.
