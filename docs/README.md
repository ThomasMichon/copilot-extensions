# Documentation — Start Here

copilot-extensions supplies reusable toolkit components. Your chosen plugin
set, repositories, accounts, policies, and venues turn them into a harness.
Read only the path your task needs; component references remain authoritative.

## Adopter reading path

| Step | Question | Page |
|------|----------|------|
| 1 | What is the toolkit? | [Root README](../README.md) |
| 2 | How do I install on the new footprint, load a plugin, and verify it? | [Installation](installation.md) |
| 3 | What should I select, and what does it require? | [Capabilities](capabilities.md) |
| 4 | How do I integrate it with my repos? | [Adoption and hypothetical deployments](adoption.md) |
| 5 | Who owns each setting and state location? | [Configuration](configuration.md) |
| 6 | How does the running system compose? | [Architecture](architecture.md) |
| 7 | How do I assemble or audit an opinionated harness? | [Harness runbook](harness-runbook.md) |

### Footprint onboarding, migration, and self-repair

- [New-footprint machine onboarding](new-footprint-bootstrap.md): fresh-machine
  bootstrap (`install/new-footprint/bootstrap.{sh,ps1}`) onto
  `~/.copilot-extensions/apps/<app>/`, local promoted footprints
  (`tools/local_promoted_footprint.py`), pure-schema marketplace overlays, and
  legacy bootstrap compatibility.
- [Migrating an existing machine](footprint-migration.md): zero-downtime
  `worktree-manager footprint migrate` (and `--rollback`) from legacy
  `~/.<app>/` roots without stopping SSH or active Copilot sessions.
- [Installation footprint and repair boundaries](installation-footprint.md):
  artifact ownership across new and legacy footprints, local promoted-footprint
  recovery (`--restore`, `--prune-only`, `.local-promotion-in-progress.json`),
  and canonical installer-equivalent repair.

For a diagram of one worker's journey from queue to cleanup, start with
[How an automated task runs](agent-lifecycle/README.md).

For interactive configuration, follow the illustrated
[Configuration workbench walkthrough](configuration-workbench.md).

For a specific plugin, go directly to the [reference index](reference-index.md)
or the [marketplace roster](../.github/plugin/marketplace.json). Installation
does not imply adoption; a successful local workflow does not prove a remote
venue or another platform works.

## Contributor and design reading

- [Contributing](../CONTRIBUTING.md): boundary, documentation-impact review,
  PR/review/merge discipline.
- [Suite invariants](INVARIANTS.md) and [transitional compatibility](COMPATIBILITY.md):
  standing non-negotiable boundaries across re-derivations and temporary
  migration shims vs. retired paradigms.
- [Testing](../TESTING.md) and [pipelines](pipelines.md): validation and
  release mechanics.
- [Patterns](patterns/README.md): how contributors build reusable components.
- [Fast application installation and cutover](patterns/fast-application-install-and-cutover.md):
  per-app contributor contract, with ideal sequence and migration tracking in
  the canonical effort; not a portfolio-wide installation promise.
- [Documentation architecture](documentation-architecture.md): page roles,
  claim ownership, and maintenance checks.
- [Visions](../visions/README.md): standing intent, not capability evidence.
- [Efforts](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/README.md): ongoing and completed campaigns.
- [Gateway-registered SSH service](../services/ssh/README.md): authenticated
  enrollment, directory notifications and an optional native Linux relay,
  composing the canonical Fleet and agent-ssh consumers.

`docs/plans/` holds planning material; a plan, milestone, or screenshot is not
proof that its subject is shipped. Confirm present-tense support in the owning
plugin's references and implementation.
