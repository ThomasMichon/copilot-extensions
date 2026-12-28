# Reference Index

Start with the [adopter reading path](README.md) for orientation. This index
preserves deeper component and planning references without duplicating their
mechanics. Plugin-local guides and skills own their current commands.

## Suite references

- [New-footprint machine onboarding](new-footprint-bootstrap.md) and
  [migrating an existing machine to the new application footprint](footprint-migration.md):
  primary fresh-machine bootstrap (`~/.copilot-extensions/apps/<app>/`),
  local promoted footprints (`tools/local_promoted_footprint.py` promote,
  `--restore`, `--prune-only`), pure-schema marketplace overlays, zero-install
  smoke verification (`tools/runtime_smoke_test.py`), legacy bootstrap
  compatibility, and repeatable single-machine / fleet migration.
- [Installation footprint and repair boundaries](installation-footprint.md):
  artifact ownership across new and legacy footprints, promoted-footprint
  recovery, and failed-installer subtask verification.
- [Suite invariants](INVARIANTS.md) and
  [transitional compatibility](COMPATIBILITY.md): non-negotiable architectural
  boundaries, active legacy bridges, and retired paradigms.
- [Architecture](architecture.md), [configuration](configuration.md), and
  [install contract](install-contract.md).
- [Harness and knowledge repositories](harness-and-knowledge.md): private-state
  binding, configuration tiers and source ownership.
- [Harness runbook](harness-runbook.md) and [architecture patterns](patterns/README.md).
- [Supplementary installables](patterns/supplementary-installables.md): adopter
  registration, the packaging-neutral adapter for non-Python applications and
  the skill-facing `supplementary which` resolution contract.
- [Contributing](../CONTRIBUTING.md), [development guide](../AGENTS.md),
  [testing](../TESTING.md), and [pipelines](pipelines.md).
- [Documentation architecture](documentation-architecture.md) and
  [documentation vision](../visions/documentation/README.md).

## Workspace and communication

| Component | References |
|-----------|------------|
| Agent Worktrees | [Overview](../plugins/agent-worktrees/README.md), [getting started](../plugins/agent-worktrees/docs/getting-started.md), [architecture](../plugins/agent-worktrees/docs/architecture.md), [CLI](../plugins/agent-worktrees/docs/cli-reference.md), [configuration](../plugins/agent-worktrees/docs/config-reference.md) |
| Pull requests | [Current extracted CLI](../plugins/agent-pull-requests/README.md) |
| Agent Bridge | [Overview](../plugins/agent-bridge/README.md), [getting started](../plugins/agent-bridge/docs/getting-started.md), [architecture](../plugins/agent-bridge/docs/architecture.md), [machine configuration](../plugins/agent-bridge/docs/machine-config.md) |
| Codespaces | [Overview/CLI/configuration](../plugins/agent-codespaces/README.md), [setup](../plugins/agent-codespaces/runbooks/codespaces-setup/RUNBOOK.md), [lifecycle](../plugins/agent-codespaces/skills/codespaces-lifecycle/SKILL.md) |
| Containers | [Overview/CLI/configuration](../plugins/agent-containers/README.md), [fleet operation](../plugins/agent-containers/skills/containers-fleet/SKILL.md) |
| SSH | [Overview](../plugins/agent-ssh/README.md) |
| Remote driver | [Opt-in extension](../plugins/agent-remote-driver/README.md) |
| Context handoff | [Overview](../plugins/context-handoff/README.md), [continuation workflow](../plugins/context-handoff/skills/context-handoff/SKILL.md), [setup](../plugins/context-handoff/runbooks/context-handoff-setup/RUNBOOK.md) |
| Task dispatch | [Queue/coordinator/CLI/MCP](../plugins/agent-dispatch/README.md) |

## Planning, evidence, and host integration

| Component | References |
|-----------|------------|
| Efforts | [Overview](../plugins/efforts/README.md), [planning](../plugins/efforts/skills/planning-efforts/SKILL.md), [schema/lifecycle reference](../plugins/efforts/skills/planning-efforts/references/efforts.md), [backlog burndown charter and continuity](../plugins/efforts/runbooks/driving-backlog-burndown/RUNBOOK.md), [repo setup](../plugins/efforts/runbooks/efforts-setup/RUNBOOK.md) |
| Visions | [Overview](../plugins/visions/README.md), [envisioning](../plugins/visions/skills/envisioning/SKILL.md), [repo setup](../plugins/visions/runbooks/visions-setup/RUNBOOK.md) |
| Logger | [Overview](../plugins/agent-logger/README.md), [one-session logging](../plugins/agent-logger/skills/log-session/SKILL.md), [backlog processing](../plugins/agent-logger/runbooks/process-backlog/RUNBOOK.md), [session-sync setup](../plugins/agent-logger/runbooks/session-sync-setup/RUNBOOK.md) |
| Index | [Indexing/retrieval owner](../plugins/agent-index/README.md) |
| MCP | [Transport/catalog/auth/materialization](../plugins/agent-mcp/README.md), [bridge workflow](../plugins/agent-mcp/skills/agent-mcp/SKILL.md) |
| Machines | [Requirements reconciliation](../plugins/agent-machines/README.md) |
| Vault | [Overview/CLI](../plugins/agent-vault/README.md), [day-to-day use](../plugins/agent-vault/skills/agent-vault/SKILL.md), [setup](../plugins/agent-vault/runbooks/agent-vault-setup/RUNBOOK.md) |
| Quota | [Session quota](../plugins/budget-guidance/README.md) |
| WSL | [Windows/WSL setup guidance](../plugins/wsl-setup/README.md) |
| Knowledge binding | [Optional private-state binding](../plugins/harness-knowledge/README.md) |
| Attribution | [Publication guidance](../plugins/ai-attribution/README.md) |
| Conduct | [Modular guidance](../plugins/agent-conduct-guidance/README.md) |

## Customization and toolkit contribution

- [Customizing Copilot overview](../plugins/customizing-copilot/README.md).
- [Authoring skills](../plugins/customizing-copilot/skills/authoring-skills/SKILL.md).
- [Defining sub-agents](../plugins/customizing-copilot/skills/defining-subagents/SKILL.md).
- [Registering MCP servers](../plugins/customizing-copilot/runbooks/registering-mcp-servers/RUNBOOK.md).
- [Installing plugins](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md).
- [Building harnesses](../plugins/customizing-copilot/runbooks/building-harnesses/RUNBOOK.md).
- [Reviewing customizations](../plugins/customizing-copilot/skills/reviewing-customizations/SKILL.md).
- [Authoring harness plugins](../plugins/customizing-copilot/runbooks/authoring-harness-plugins/RUNBOOK.md).
- [Diagnosing CLI startup](../plugins/customizing-copilot/runbooks/diagnosing-copilot-cli-startup/RUNBOOK.md).
- [Hoisting plugin agents](../plugins/customizing-copilot/runbooks/hoisting-plugin-agents/RUNBOOK.md).
- [Componentizing modules](../plugins/customizing-copilot/runbooks/componentizing-modules/RUNBOOK.md).
- [Evaluating guidance changes](../plugins/customizing-copilot/skills/evaluating-guidance-changes/SKILL.md).
- [Toolkit harness overview](../plugins/copilot-extensions-harness/README.md),
  [optional maintainer procedures](../plugins/copilot-extensions-maintainer/README.md),
  [contribution workflow](../plugins/copilot-extensions-maintainer/skills/contributing-to-copilot-extensions/SKILL.md),
  and [toolkit diagnosis](../plugins/copilot-extensions-harness/skills/diagnosing-copilot-extensions/SKILL.md).

## Planning material, not installation promises

The references below are retained for design/history, not presented as evidence
of current support:

- [Plugin consolidation discussion](plans/plugin-consolidation.md).
- [Rollout-readiness plan](plans/rollout-readiness.md).
- [Fresh-box validation plan](plans/fresh-devbox-validation.md).
- [Standing visions](../visions/README.md) and [campaign index](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/README.md).

The [marketplace manifest](../.github/plugin/marketplace.json) is the complete
plugin roster. Standalone products such as
[Worktree Manager](../worktree-manager/README.md),
[fleet-manager](../fleet-manager/README.md), and
[agent-dispatch-service](../services/dispatch/README.md) have separate
entry points and are not counted as marketplace plugins.
