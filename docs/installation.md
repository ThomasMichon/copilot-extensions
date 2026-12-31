# Installation and First Use

Choose one useful capability before assembling a deployment. A plugin can be
used independently where its owner documents that path. The toolkit does not
install an operator's complete harness, identities, or repository policy.

## New application footprint and promoted install-sources

Managed runtime deployments use the unified **new application footprint** under
`~/.copilot-extensions/apps/<app>/` (selected by
`~/.copilot-extensions/install-footprint` containing `new`) and install strictly
from a **promoted footprint**:

- **Official promoted `main` releases** (built and validated by the promotion
  pipeline with pre-built wheels and `.github/release-pipeline-state.json`), or
- **Machine-local promoted footprints** built atomically to a constant target
  directory via `tools/local_promoted_footprint.py` and selected by
  bootstrap `--promoted-footprint` / `-PromotedFootprint` >
  `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` >
  `~/.copilot-extensions/promoted-footprint-override.json` (never under
  `~/.copilot/`; update commands use the env var or persistent file).

Raw source checkouts (`dev`, PR branches, or trees with unconsumed
`.changefiles/`) are **never** valid install-sources.

| Starting point | Recommended path |
|---|---|
| **Fresh machine (managed harness/runtimes)** | Run `install/new-footprint/bootstrap.{sh,ps1}` with `--force-new-footprint` / `-ForceNewFootprint` ([New-footprint onboarding](new-footprint-bootstrap.md)). |
| **Existing legacy (`~/.<app>/`) machine** | Migrate in place without stopping SSH or active Copilot sessions via `worktree-manager footprint migrate` ([Footprint migration runbook](footprint-migration.md)). |
| **Existing legacy machine staying on legacy for now** | Keep using `worktree-manager/bootstrap.{sh,ps1}` (`~/.worktree-manager/`) and `<repo> update`; the legacy bootstrap remains supported while `~/.copilot-extensions/install-footprint` is unset or `legacy`. |
| **Single payload-only plugin (no managed runtime)** | Load directly through Copilot CLI marketplace settings below. |

When a machine configures a local promoted-footprint override, managed
checkouts receive a pure-schema, git-excluded
`<checkout>/.github/copilot/settings.local.json` overlay pointing
`extraKnownMarketplaces.copilot-extensions` to `<root>/marketplace`
(`source: "directory"`), with ownership provenance stored outside `~/.copilot/`
in `~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json`
(reconciled by `agent-worktrees refresh-promoted-overlays`).

## Load the marketplace payload

With an installed and authorized Copilot CLI, this is the **user-global**
installation path (it affects sessions beyond one repository):

```bash
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install customizing-copilot@copilot-extensions
```

This example loads customization skills, not a runtime service. For a
repository-scoped choice, use the settings path below instead of a global
install command. To select a
different capability, replace the plugin name with one from the
[marketplace](../.github/plugin/marketplace.json). Restart the session and
verify the expected skills or extension are present.

For repeatable repository-scoped selection, use
[installing-plugins](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md).
The following is a **minimal example**, not a default full harness:

```json
{
  "extraKnownMarketplaces": {
    "copilot-extensions": {
      "source": {
        "source": "github",
        "repo": "ThomasMichon/copilot-extensions"
      }
    }
  },
  "enabledPlugins": {
    "customizing-copilot@copilot-extensions": true
  }
}
```

The owner guide places this in `.github/copilot/settings.json`. Preserve
existing settings rather than overwriting the file. Plugin loading does not
require experimental mode. Repository settings participate only when the
repository is trusted; ACP sessions require persisted trust because they
cannot present the interactive trust prompt.

**Session extensions have a separate activation boundary.** The current
extension loader reads user-level `enabledPlugins` and persisted install
state without merging repository settings. For a selected extension-backed
capability, use deliberate user-level enablement/global installation and
verify that the extension loaded; a repo-only payload setting is not enough.
For this documented session-extension path, also set `"experimental": true`
in `~/.copilot/settings.json`, as required by the
[session-extension install contract](install-contract.md).
This additional extension gate is distinct from ordinary plugin loading.
Installed inventory alone is not activation. See the
[installation owner's scoping caveats](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md)
and the [configuration ownership map](configuration.md).

## Payload, runtime, and adoption are different steps

1. **Payload:** Copilot loads the selected plugin's skills, hooks, and
   extensions. Payload-only means no separately installed Python package; it
   does not mean every hook/extension needs no Python, Node, or CLI tools.
2. **Runtime:** a runtime-backed plugin deploys a versioned Python application
   under `~/.copilot-extensions/apps/<app>/versions/<slot>/.venv` on the new
   footprint (or `~/.<app>/` on legacy-footprint machines) and, where
   applicable, a service. Durable configuration and user data remain outside
   immutable version slots. Use the new-footprint bootstrap / `<repo> update`
   or the selected plugin's setup guide; do not assume payload installation
   proves runtime readiness.
3. **Adoption:** explicitly integrate the plugin with a repository or machine
   profile using its documented `register`, `adopt`, or setup operation.
   [Install/update do not edit committed repo policy](patterns/install-vs-adopt-boundary.md).

For standalone local worktrees, follow
[Agent Worktrees Getting Started](../plugins/agent-worktrees/docs/getting-started.md).
For managed harness and mesh setup, start with
[New-footprint onboarding](new-footprint-bootstrap.md) (or
[Footprint migration](footprint-migration.md) on existing legacy machines) and
use the [setup skill](../plugins/agent-worktrees/skills/copilot-extensions-setup/SKILL.md)
for task-time adoption and optional-plugin wiring. Other runtime plugins have
their own setup owners in the [reference index](reference-index.md).

## Requirements and platform scope

| Selected workflow | Requirement/evidence owner |
|-------------------|----------------------------|
| Copilot payloads | Copilot CLI access and plugin loading; [installation skill](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md) |
| Local worktrees | Python 3.11+, Git 2.15+, Copilot CLI; [standalone guide](../plugins/agent-worktrees/docs/getting-started.md#prerequisites) |
| Python runtime plugins | Current plugin `pyproject.toml` files declare Python >=3.11; `uv` and versioned deployment are governed by the [install contract](install-contract.md) |
| Codespaces | GitHub CLI/access, SSH and selected relay policy; [Codespaces setup](../plugins/agent-codespaces/runbooks/codespaces-setup/RUNBOOK.md) |
| Container fleet operations | Reachable Docker provider and its host/guest requirements; [container owner](../plugins/agent-containers/README.md) |
| Vault | A user-selected KeePassXC database and `keepassxc-cli`; [vault setup](../plugins/agent-vault/runbooks/agent-vault-setup/RUNBOOK.md) |
| WSL setup | Windows with the WSL2 workflow being configured; [WSL owner](../plugins/wsl-setup/README.md) |

Windows and Linux/WSL are common runtime deployment targets, not a universal
assurance for every workflow. macOS support is component-specific:
the worktrees standalone guide includes a Linux/macOS init path, while
[Agent Bridge](../plugins/agent-bridge/README.md) explicitly lists macOS as
planned. A POSIX script or portable skill alone is not proof that a daemon,
credential source, container host, or launch mechanism is supported there.
Follow each selected component's documented platform path and prerequisites.

## Verify the capability you actually selected

- **Managed runtime footprint (zero-install smoke test):** from a local
  `copilot-extensions` checkout root, run
  `python3 tools/runtime_smoke_test.py [--project <name>] [--json]` (or add
  `--ssh <alias>` to stream the script and its sibling probes module over stdin
  to a remote host without a remote checkout). It verifies CLI aliases across
  contexts, service readiness and version convergence, read-only vault
  continuity, dispatch/handoff health, bridge-vs-mux session parity,
  disposable-Mux Picker TUI rendering, and launch-plan resolution in `<=5 min`
  with zero installs.
- Verify the plugin loaded in a fresh session.
- For a standalone runtime, run the owner's version/status or readiness check
  on `PATH`; verify the service only if that capability has one.
- For adoption, check the registered repo/profile and a harmless local
  operation before introducing remote resources or credentials.
- Record the actual platform, version, venue, and result. A status command
  proves that command's contract, not all integrations in the suite.

New-footprint onboarding is driven by `install/new-footprint/bootstrap.{sh,ps1}`
and [Worktree Manager](../worktree-manager/README.md); the legacy
`worktree-manager/bootstrap.{sh,ps1}` path remains intact for legacy-footprint
machines. Neither is required to load a payload-only skill plugin.

For adopter-provided feed defaults before Python or uv is installed, the
standard Manager bootstrap accepts a small
[toolchain configuration file](../worktree-manager/docs/toolchain-configuration.md).
Package indexes, managed Python/uv acquisition and npm registries remain
separate channels; this does not select organization-specific defaults or
provide a Node binary mirror.

## Maintenance and recovery

For an adopted deployment on either footprint, `<repo> update` (or
`worktree-manager update` / `agent-worktrees update` when no project binstub
exists) is the management path for refreshing registered payloads and
reconciling runtimes and services. Follow
[the unified update contract](../CONTRIBUTING.md#deploying-one-command--repo-update)
and the selected plugin's owner. For a standalone deployment, use that owner's
documented maintenance path. Do not patch installed payload or runtime code.

For machines consuming a **local promoted footprint**:
- **Rollback:** `python3 tools/local_promoted_footprint.py --restore <backup-dir> --output <root>`,
  then re-run `<repo> update` and `python3 tools/runtime_smoke_test.py`.
  Forward promotion checks the current marketplace receipt before backing it up.
  If files are missing, changed, or unexpectedly present, promotion can
  still install verified staged contents, but does not archive the damaged
  marketplace as a rollback backup. A retry of a marked interruption
  likewise rebuilds without archiving the partial live tree.
  Unlisted bytecode directly under `__pycache__`
  is not payload: restore omits it from the restored tree without changing the
  backup. Manifest-listed files still require exact digests.
- **Disk cleanup (pruning):** `python3 tools/local_promoted_footprint.py --prune-only --output <root>`
  (with `--protect-backup`, `--retain-backups`, and `--protect-generation`)
  prunes excess rollback backups, retired legacy generations, and orphaned
  staging directories while honoring active footprint leases and live-session
  leases. Run pruning on the same schedule as promotion.
- **Marketplace overlay refresh:** `agent-worktrees refresh-promoted-overlays`
  reconciles `<checkout>/.github/copilot/settings.local.json` across managed
  anchors and active worktrees (or cleanly retires them when the override is
  removed).

For failed/refused installer subtasks, interrupted local promotions, or stale
operational guards, the
[footprint and repair reference](installation-footprint.md#installer-equivalent-repair)
distinguishes authorized canonical artifact/configuration repair from
monkey-patching, maps failure to the owning subtask, and defines consumer
verification. It preserves the selected authentic release and operator state;
it does not authorize factory reset or optional-service activation.
Source changes land through [contribution](../CONTRIBUTING.md), and a merge to
`dev` is not a release or local rollout.

Before removal, inspect the owner's uninstall and configuration-purge options:
[worktrees](../plugins/agent-worktrees/docs/cli-reference.md),
[bridge](../plugins/agent-bridge/docs/getting-started.md),
[Codespaces](../plugins/agent-codespaces/README.md), and each additional selected
plugin. To revert a migrated machine from `~/.copilot-extensions/apps/` back to
legacy `~/.<app>/`, use
[footprint rollback](footprint-migration.md#rolling-back-to-the-legacy-footprint)
rather than deleting directories manually. Repository-level `tools/reset.ps1`
and `tools/reset.sh` are limited source-checkout recovery tools, not universal
plugin cleanup promises. Inspect their documented scope before using them;
never delete managed worktrees or `~/.copilot-extensions/` wholesale.

For clone recovery after the `main` history rewrite, use
[pipeline recovery](pipelines.md#if-mains-history-is-force-rewritten).

## Next

[Capabilities](capabilities.md) → [adoption](adoption.md) →
[configuration](configuration.md). For exact procedures, use the
[reference index](reference-index.md).
