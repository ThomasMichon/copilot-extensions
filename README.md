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

## Quick Start

### 1. Onboard a machine onto the new application footprint (recommended)

The current toolkit footprint installs managed applications under
`~/.copilot-extensions/apps/<app>/` (selected by
`~/.copilot-extensions/install-footprint` containing `new`) from a **promoted
footprint** — either an official promoted `main` release or an opted-in
machine-local promoted footprint. Raw source checkouts (`dev`, PR branches) are
never valid install-sources.

For a **fresh machine** (requires **Git** and **`uv`** on `PATH`; the
streamed bootstrap does not install them — see
[New-footprint machine onboarding](docs/new-footprint-bootstrap.md) for
prerequisites, authentication, SSH automation, and `--promoted-footprint` /
`-PromotedFootprint` options):

```bash
# Linux / macOS / WSL
url=https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.sh
curl -fsSL "$url" | bash -s -- --force-new-footprint --srcroot "$HOME/src" --repo example/harness
```

```powershell
# Windows (PowerShell)
$url = 'https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.ps1'
& ([scriptblock]::Create((Invoke-RestMethod $url))) -ForceNewFootprint -SrcRoot "$HOME\src" -Repo 'example/harness'
```

Verify the installed runtime footprint from a local `copilot-extensions`
checkout (the streamed bootstrap cleans up its temporary toolkit checkout, and
the script imports sibling modules in `tools/`, so run from a cloned checkout
root; stdlib-only Python 3.9+, `<=5 min`, zero installs):

```bash
python3 tools/runtime_smoke_test.py
```

### 2. Or load a single payload-only plugin from the marketplace

If you only want a standalone skill plugin without deploying managed runtimes:

```bash
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install customizing-copilot@copilot-extensions
```

Restart Copilot CLI and verify the plugin's skills are available. Follow
[installation](docs/installation.md) for repository-scoped settings
(`.github/copilot/settings.json`), activation/trust and extension scope,
promoted-footprint rules, runtime prerequisites, and first-use checks. For
isolated local git sessions without mesh siblings, see
[agent-worktrees](plugins/agent-worktrees/docs/getting-started.md).

**Payload is not runtime.** Skills, hooks, and extensions arrive through the
marketplace. Runtime-backed plugins also deploy a versioned Python application
under `~/.copilot-extensions/apps/<app>/` (or `~/.<app>/` on legacy-footprint
machines) and, where applicable, a service. Use the new-footprint onboarding /
`<repo> update` flow or the selected plugin's setup guide rather than assuming
payload installation deploys a daemon.

| Next question | Read |
|---------------|------|
| How do I onboard a fresh machine onto the new footprint? | [New-footprint onboarding](docs/new-footprint-bootstrap.md) |
| How do I migrate an existing legacy (`~/.<app>`) machine safely? | [Legacy-to-new footprint migration](docs/footprint-migration.md) |
| How do I diagnose or repair an installed footprint? | [Installation footprint & repair boundaries](docs/installation-footprint.md) |
| How does a queued task become a working agent? | [Follow one automated task](docs/agent-lifecycle/README.md) |
| What can I compose, and what does it depend on? | [Capabilities](docs/capabilities.md) |
| How do I adopt a repo or grow a deployment? | [Adoption and hypothetical examples](docs/adoption.md) |
| Where do settings, credentials, and machine state belong? | [Configuration](docs/configuration.md) |
| How do the components actually relate? | [Architecture](docs/architecture.md) |
| Where is the complete reading map? | [Documentation index](docs/README.md) |

### Migrating from the legacy footprint & legacy bootstrap compatibility

Existing machines running the legacy per-plugin `~/.<app>/` layout can migrate
in place to `~/.copilot-extensions/apps/<app>/` **without stopping SSH or
active Copilot sessions** using `worktree-manager footprint migrate` (which
installs legacy forwarding shims and supports full `--rollback`). Follow
[Migrating an existing machine to the new application footprint](docs/footprint-migration.md).

The legacy [Worktree Manager bootstrap](worktree-manager/README.md)
(`worktree-manager/bootstrap.{sh,ps1}`, targeting `~/.worktree-manager/` when
`~/.copilot-extensions/install-footprint` is unset or `legacy`) remains intact
and functional so existing legacy-footprint machines continue operating until
migrated. See [Transitional compatibility](docs/COMPATIBILITY.md) for the
active transitional bridges and retired paradigms.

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
| [budget-guidance](plugins/budget-guidance/) | Attributable budget posture and bounded exact-session cues |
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

## Updating

For an adopted harness on either footprint, run the project binstub
`<repo> update` (or `worktree-manager update` / `agent-worktrees update` when
no project binstub exists) to refresh payloads and reconcile application
runtimes and services. Payload-only `copilot plugin update` does not update a
deployed runtime. After updating, verify host readiness with
`python3 tools/runtime_smoke_test.py`.

Machines using a local promoted footprint can promote a candidate with
`tools/local_promoted_footprint.py`, roll back transactionally with
`--restore <backup-dir> --output <root>`, prune excess rollback backups and
retired generations on the same schedule with `--prune-only --output <root>`,
and reconcile pure-schema `<checkout>/.github/copilot/settings.local.json`
overlays with `agent-worktrees refresh-promoted-overlays`. Follow
[installation and maintenance](docs/installation.md#maintenance-and-recovery)
and [installation footprint & repair](docs/installation-footprint.md) for the
applicable owner and recovery path.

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
