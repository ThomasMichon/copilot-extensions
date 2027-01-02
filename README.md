# copilot-extensions

**Extend the reach of [Copilot](https://docs.github.com/copilot/how-tos/use-copilot-agents/use-copilot-cli)**
across repositories, machines, agents, harnesses and interaction surfaces.
For example, an agent can locate a related project, coordinate work with
a remote session and track the result without sharing a checkout.
[Choose the capabilities](docs/capabilities.md) for your own agent harness.

This repository supplies reusable components—not a preconfigured operator
harness. You own your repositories, workflow policy, accounts, credentials,
and deployment topology. A local capability does not require a machine fleet,
and installing the marketplace does not adopt your repositories.

## Install and Update

`copilot-extensions` installs its managed tools and services under
`~/.copilot-extensions/apps/<app>/` and places commands on your `PATH` under
`~/.local/bin/`. Every install and update comes from a **promoted release**
(an official `main` release or an opted-in local promoted build), never from a
raw `dev` or feature checkout.

### Install on a fresh machine

**Prerequisites:** Install **Git** and **[uv](https://docs.astral.sh/uv/getting-started/installation/)**
and verify both are on `PATH` before running the bootstrap command.

**Windows (PowerShell):**

```powershell
& ([scriptblock]::Create((Invoke-RestMethod 'https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.ps1'))) -ForceNewFootprint
```

**Linux / macOS / WSL (Bash):**

```bash
curl -fsSL https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.sh | bash -s -- --force-new-footprint
```

When run in an interactive terminal without repository or directory flags, the
installer:

- Enables the unified app layout (`~/.copilot-extensions/install-footprint` set to `new`).
- Prompts for your target harness repository (GitHub `owner/repo`, HTTPS URL, or local checkout path; press **Enter** to install Worktree Manager alone).
- Reuses your configured source root (`srcroot`) if one is already set, or asks you to confirm a source root directory (default `~/src`, or the parent folder of a local checkout).
- Installs Worktree Manager and the tools and services required by your harness under `~/.copilot-extensions/apps/`.
- Places ready-to-run commands (`worktree-manager`, `agent-*`, and your `<harness>` command) in `~/.local/bin/`.
- Keeps your durable configuration and data outside version slots and writes no non-Copilot files under `~/.copilot/`.

For scripted or non-interactive runs, pass `-Repo`, `-SrcRoot`,
`-KnowledgeRepo`, or `-FeedProxy` (PowerShell) / `--repo`, `--srcroot`,
`--knowledge-repo`, or `--feed-proxy` (Bash). If `-Repo` / `--repo` points to a
local checkout containing `.copilot-extensions/toolchain.conf`, the installer
configures `uv` and `pip` for that package feed automatically.

Open a new terminal and verify the installation:

```bash
worktree-manager --version
```

For authentication, Azure Repos URLs, corporate Python package feeds, SSH
automation, and local promoted builds, see
[New-footprint machine onboarding](docs/new-footprint-bootstrap.md).

### Update an installed machine

To update both Copilot plugins and their deployed Python runtimes and services
in one step, run your harness update command:

```bash
<your-harness> update
```

If you have not adopted a harness repository (Worktree Manager alone), run:

```bash
worktree-manager update --target worktree-manager
```

`copilot plugin update` refreshes skills and hooks only; it does **not** update
installed Python runtimes or background services. On a machine already using
the **new** layout (`~/.copilot-extensions/install-footprint` set to `new`),
if a command or launcher is damaged, you can safely re-run the Install
bootstrap command above without `-ForceNewFootprint` / `--force-new-footprint`
to repair the installation while preserving your configuration and data. On a
legacy (`~/.<app>/`) machine, use the legacy Worktree Manager bootstrap
(`worktree-manager/bootstrap.{sh,ps1}`) instead—enabling the new selector does
not migrate existing legacy state.

### Migrate an existing legacy (`~/.<app>/`) machine

If this machine already runs the older per-plugin `~/.<app>/` layout, migrate
in place **without stopping SSH or active Copilot sessions**:

```bash
# 1. Check readiness (read-only) and clear any reported blockers
worktree-manager footprint migrate --plan

# 2. Prepare writers per the migration runbook (for example, verify Bridge has
#    no hosted sessions before stopping it; --plan can report ready while writers run)

# 3. Run the migration in the background (pass --owner-session <id> outside a Copilot session)
worktree-manager footprint migrate --apply --detach

# 4. Monitor progress until outcome is "applied"
worktree-manager footprint migrate --status
```

Forward migration installs compatibility shims so Copilot sessions started
before the switch keep working, and retains a rollback journal so you can
return to the legacy layout with `worktree-manager footprint migrate --rollback --detach`
(pass `--owner-session <id>` outside a Copilot session).
See [Migrating an existing machine to the new application footprint](docs/footprint-migration.md)
for the complete step-by-step runbook.

### Or load a single skill-only plugin from the marketplace

If you only want a standalone skill plugin without installing managed runtimes:

```bash
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install customizing-copilot@copilot-extensions
```

Restart Copilot CLI and verify the plugin's skills are available. Follow
[installation](docs/installation.md) for repository-scoped settings
(`.github/copilot/settings.json`), trust and extension scope, runtime
prerequisites, and first-use checks. For isolated local Git sessions without
multi-machine tools, see
[agent-worktrees](plugins/agent-worktrees/docs/getting-started.md).

**Payload is not runtime.** Skills, hooks, and extensions arrive through the
marketplace. Runtime-backed plugins also install a versioned Python app under
`~/.copilot-extensions/apps/<app>/` (or `~/.<app>/` on legacy machines) and,
where needed, a background service. Use the **Install and Update** commands
above rather than assuming marketplace installation starts a daemon.

| Next question | Read |
|---------------|------|
| How do I install on a fresh machine or use a local promoted build? | [New-footprint onboarding](docs/new-footprint-bootstrap.md) |
| How do I migrate an existing legacy (`~/.<app>`) machine safely? | [Legacy-to-new footprint migration](docs/footprint-migration.md) |
| How do I diagnose or repair an installed footprint? | [Installation footprint & repair boundaries](docs/installation-footprint.md) |
| How does a queued task become a working agent? | [Follow one automated task](docs/agent-lifecycle/README.md) |
| What can I compose, and what does it depend on? | [Capabilities](docs/capabilities.md) |
| How do I adopt a repo or grow a deployment? | [Adoption and hypothetical examples](docs/adoption.md) |
| Where do settings, credentials, and machine state belong? | [Configuration](docs/configuration.md) |
| How do the components actually relate? | [Architecture](docs/architecture.md) |
| Where is the complete reading map? | [Documentation index](docs/README.md) |

> **Legacy compatibility:** Machines whose `~/.copilot-extensions/install-footprint`
> file is unset or set to `legacy` continue to work with the legacy Worktree
> Manager bootstrap (`worktree-manager/bootstrap.{sh,ps1}`). See
> [Transitional compatibility](docs/COMPATIBILITY.md) for active bridges.

## Capability families

- **Workspace and source control:** isolated worktrees, repository adoption,
  lifecycle tracking, and explicitly addressed pull-request operations.
- **Coordination and continuity:** live session messaging, durable queued
  tasks, context handoffs, and opt-in remote drivability.
- **Execution venues and connectivity:** GitHub Codespaces, local Docker
  fleets, SSH profiles, and Windows/WSL setup guidance.
- **Evidence and retrieval:** structured session logs and configured indexing.
- **Harness design and policy:** customization, efforts, visions, attribution,
  conduct guidance, and optional private-knowledge binding.
- **Host integration:** MCP bridges, machine-state reconciliation, a local
  secret store, and offline budget posture.

These are selection categories, not installed bundles. See
[capabilities and support boundaries](docs/capabilities.md#support-and-dependencies)
before choosing a platform or enabling an integration.

## Plugin catalog

The canonical roster and versions live in
[the marketplace manifest](.github/plugin/marketplace.json). Follow a plugin's
README for its current scope and setup; this table is discovery, not a promise
that every feature or platform is supported by every component.

| Plugin | What to use it for |
|--------|--------------------|
| [agent-worktrees](plugins/agent-worktrees/) | Local worktree sessions, repo adoption, tracked lifecycle, and project commands |
| [agent-pull-requests](plugins/agent-pull-requests/) | Explicit `owner/repo` PR status/create/merge/wait without a local checkout; account resolution uses agent-worktrees |
| [agent-bridge](plugins/agent-bridge/) | Persistent live session communication across adopted boundaries |
| [agent-codespaces](plugins/agent-codespaces/) | GitHub Codespace lifecycle and optional bridge/credential-relay integration |
| [agent-containers](plugins/agent-containers/) | Local Docker fleet lifecycle, leases, and container dispatch |
| [agent-mcp](plugins/agent-mcp/) | Upstream HTTP/stdio MCP transport, host credential injection, catalog reshaping, and materialization |
| [agent-ssh](plugins/agent-ssh/) | Registry-based SSH profiles and connectivity verification |
| [agent-remote-driver](plugins/agent-remote-driver/) | Opt-in SDK extension for live session attach/send/steer/abort; not default-enabled |
| [efforts](plugins/efforts/) | Adopt and coordinate durable planned work; read and update opt-in agendas |
| [visions](plugins/visions/) | Maintain standing intent separately from implementation progress |
| [agent-modules](plugins/agent-modules/) | Guide isolated module development, independent behavioral audits and versioned composition |
| [agent-logger](plugins/agent-logger/) | Structured session logs, digests, and configured session synchronization |
| [context-handoff](plugins/context-handoff/) | Continuity policy, context awareness, and successor-session handoffs |
| [agent-dispatch](plugins/agent-dispatch/) | Durable task queues, claims, supervision, and declarative worker loops |
| [agent-roles](plugins/agent-roles/) | Sustained fleet-monitor, PR-review and scoped issue-triage charters, independent of task queues and transports |
| [agent-index](plugins/agent-index/) | Configured indexing/retrieval with a lightweight client and optional managed host |
| [agent-machines](plugins/agent-machines/) | Reconcile explicitly declared machine requirements |
| [agent-vault](plugins/agent-vault/) | Local KeePassXC-backed secrets fetched on demand |
| [customizing-copilot](plugins/customizing-copilot/) | Author and diagnose skills, agents, plugins, MCP registrations, and harnesses |
| [copilot-extensions-harness](plugins/copilot-extensions-harness/) | Consumer diagnosis and canonical local-repair boundaries; no automatic source work |
| [copilot-extensions-maintainer](plugins/copilot-extensions-maintainer/) | Opt-in source contribution, review and clean-room procedures for assigned work |
| [wsl-setup](plugins/wsl-setup/) | Windows WSL2 setup and troubleshooting |
| [harness-knowledge](plugins/harness-knowledge/) | Bind a stateless harness to a separately selected private knowledge repo |
| [ai-attribution](plugins/ai-attribution/) | Publication-policy guidance and attribution workflows |
| [budget-guidance](plugins/budget-guidance/) | On-demand monthly quota and usage from the requesting session |
| [agent-conduct-guidance](plugins/agent-conduct-guidance/) | Modular delegation, headless-process, scratch-space, secret-masking, and blocker-review guidance |

## Concepts: the control-harness repo

A harness is a repository or configuration that gives agents a coherent
working context: instructions, selected plugins, workflow policy, and references
to the repositories they operate on. It can share a product repository or be a
separate control repo. Neither a private knowledge repo nor remote execution
is required for every adopter.

[Adoption](docs/adoption.md) explains the install/adopt boundary and shows
**hypothetical** small, split-state, and remote deployments. The
[harness runbook](docs/harness-runbook.md) is an opinionated assembly recipe,
not the only supported way to use an individual plugin.

## Architecture at a glance

The suite separates **source footprints** (raw development checkouts, never
valid install-sources) from **promoted footprints** (official promoted `main`
releases or machine-local constant-target promoted footprints produced by
`tools/local_promoted_footprint.py`), and separates marketplace payloads from
Manager-owned application runtimes under `~/.copilot-extensions/apps/<app>/`.
Public commands resolve directly from `PATH` (`~/.local/bin` and per-project
`<repo>` binstubs), while durable configuration and state remain outside
immutable version slots and `~/.copilot/` stays free of non-Copilot files.
Optional providers compose with the bridge rather than becoming a mandatory
central installation. See [architecture](docs/architecture.md),
[suite invariants](docs/INVARIANTS.md), and the
[install contract](docs/install-contract.md) for the real ownership boundaries.

<p align="center">
  <img src="docs/assets/worktree-picker.gif"
       alt="The Worktree Picker: an interactive terminal front door listing worktree-backed agents across machines and environments, with live state, sync tags, and per-worktree actions"
       width="900">
</p>

<p align="center"><em>The <strong>Worktree Picker</strong> — the front door to your fleet of
worktree-backed agents, at a glance across every machine.</em></p>

This existing preview is illustrative, not platform or build-provenance
evidence. Fresh preview capture remains tracked independently in
[adopter-material-refresh](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/active/adopter-material-refresh/README.md).
The standalone [Worktree Manager](worktree-manager/README.md) orchestrates the
new application footprint (via `install/new-footprint/bootstrap.{sh,ps1}` and
`worktree-manager footprint migrate`) while keeping its legacy
`worktree-manager/bootstrap.{sh,ps1}` entry functional for unmigrated machines.

## Local promoted builds and advanced maintenance

For everyday updates, run `<your-harness> update` or `worktree-manager update`
(see [Install and Update](#update-an-installed-machine)).

If you test or run a local promoted build from a `copilot-extensions` checkout,
manage it with `tools/local_promoted_footprint.py`:

- Promote a committed revision (for example, `origin/dev`):
  `python3 tools/local_promoted_footprint.py --source-checkout <checkout> --commit origin/dev --output <root>`
- Roll back to a prior backup:
  `python3 tools/local_promoted_footprint.py --restore <backup-dir> --output <root>`
- Prune old backups and retired generations:
  `python3 tools/local_promoted_footprint.py --prune-only --output <root>`
- Refresh local marketplace overlays in managed checkouts:
  `agent-worktrees refresh-promoted-overlays`
- Verify the installed runtime footprint from a local checkout:
  `python3 tools/runtime_smoke_test.py`

For ownership rules and recovery procedures, see
[Installation and maintenance](docs/installation.md#maintenance-and-recovery)
and [Installation footprint and repair boundaries](docs/installation-footprint.md).

## Having trouble with your install?

Start with read-only checks before changing anything, then use the smallest
recovery path that fits the failure.

### 1. Run doctor and health checks (read-only)

```bash
worktree-manager doctor --json
agent-worktrees doctor --json
worktree-manager footprint migrate --status
```

Check `~/.copilot-extensions/install-footprint` to confirm whether this machine
uses the `new` layout (`~/.copilot-extensions/apps/<app>/`) or the `legacy`
layout (`~/.<app>/`). From a local `copilot-extensions` checkout, you can also
run the zero-install smoke test:

```bash
python3 tools/runtime_smoke_test.py --json
```

### 2. Repair in place (preserves your configuration and data)

- **Refresh runtimes and services:** run `<your-harness> update` (or
  `worktree-manager update`).
- **Repair damaged launchers or slots on a `new` footprint machine:** re-run
  the single-line [Install command](#install-on-a-fresh-machine) **without**
  `-ForceNewFootprint` / `--force-new-footprint`. Existing registrations,
  configuration, and durable state are preserved.
- **Fix stale local marketplace overlays (`.github/copilot/settings.local.json`):**
  run `agent-worktrees refresh-promoted-overlays --json`.
- **Migrate or roll back between `legacy` and `new`:** follow the
  [footprint migration runbook](docs/footprint-migration.md) using
  `worktree-manager footprint migrate --plan`, `--apply --detach`, `--status`,
  or `--rollback --detach`.

### 3. Clean and reinstall safely

Never delete `~/.copilot-extensions/` wholesale and never delete a managed
worktree directory by hand. Your source repositories, managed worktrees,
registry (`~/.copilot-extensions/registry/`), and durable app data
(`~/.copilot-extensions/apps/<app>/state/`) stay separate from immutable
version slots.

1. Stop active background writers through their own owners (close Picker
   windows; confirm Bridge has no hosted sessions before stopping it; stop
   Dispatch supervisors). Do not kill active Copilot or SSH sessions.
2. To revert a migrated machine to the legacy layout, run
   `worktree-manager footprint migrate --rollback --detach`
   ([rollback steps](docs/footprint-migration.md#rolling-back-to-the-legacy-footprint)).
3. To uninstall individual components before a clean reinstall, inspect each
   owner's uninstall and configuration-removal options in
   [Maintenance and recovery](docs/installation.md#maintenance-and-recovery) and
   [Installation footprint and repair boundaries](docs/installation-footprint.md).
4. Re-run the single-line [Install command](#install-on-a-fresh-machine) to
   reconstruct the canonical application footprint cleanly.

## Uninstalling / baseline reset

Use the selected plugin's uninstall/recovery procedure and inspect its
configuration-removal options first. On the new application footprint, never
delete `~/.copilot-extensions/` wholesale or delete a managed worktree by hand;
for a migrated machine that needs to return to `~/.<app>/`, use
`worktree-manager footprint migrate --rollback`
([migration runbook](docs/footprint-migration.md#rolling-back-to-the-legacy-footprint)).
[Installation](docs/installation.md#maintenance-and-recovery) links the
component owners and repository-level reset tools.

## Documentation

- [Adopter documentation index](docs/README.md): the primary reading path.
- [Reference index](docs/reference-index.md): deeper setup, command, design,
  and recovery references, including the references formerly listed here.
- [Contributing](CONTRIBUTING.md), [development guide](AGENTS.md), and
  [testing](TESTING.md): change and validate the toolkit itself.
- [Visions](visions/README.md): what should be, not a shipped-feature catalog.

If your clone predates the `main` history rewrite, follow
[the pipeline recovery procedure](docs/pipelines.md#if-mains-history-is-force-rewritten).
`dev` was not affected; the detailed record is in
[main-history-rewrite](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/done/main-history-rewrite/README.md).

## License

[MIT](LICENSE)
