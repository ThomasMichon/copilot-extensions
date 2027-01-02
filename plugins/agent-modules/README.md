# agent-modules

Use this guidance when a module is a **replaceable decision maker** with
a public contract and a dedicated builder. A queue module decides who
gets the last slot; an application stores the reservation and launches
the worker. The same decisions can run against an in-memory simulation.
This is not a guide to imports, packages or splitting long files.

Enable `agent-modules@copilot-extensions` in the target project's Copilot
settings. In a fresh trusted session, check `copilot skill list --json`
for the enabled skills and their source. Enabling guidance and adopting
the convention are separate. The latter uses the repository file
`.copilot-extensions/modules/config.yaml`:

```yaml
schema_version: 1
modules_root: modules
```

| Ask | Skill | Expected handoff |
|---|---|---|
| Prepare this repository for module development | [setting-up-modules](skills/setting-up-modules/SKILL.md) | Root, inventory, capabilities and reviewed setup changes |
| Specify a decision boundary | [defining-modules](skills/defining-modules/SKILL.md) | Declaration, charter, behavior and cases |
| Check whether a builder has enough information | [validating-modules](skills/validating-modules/SKILL.md) | Definition verdict, witnesses and input lock |
| Update or rebuild through a module agent | [driving-modules](skills/driving-modules/SKILL.md) | Explicit adoption and unchanged candidate, or blocker |
| Qualify a candidate against its contract | [auditing-modules](skills/auditing-modules/SKILL.md) | Independent observations and scoped verdict |
| Select and test the application graph | [composing-modules](skills/composing-modules/SKILL.md) | Exact selection, integration result and release obligations |

The [repository convention](skills/setting-up-modules/references/repository.md)
defines what is reviewed. Always exclude module `src/` and `docs/` from
routine PR code review, regardless of author. Keep tests, specifications,
guidance, bindings and reviewer policy in review. The plugin neither
changes forge settings nor grants merge authority.

## Dependencies and limits

The skills and examples are self-contained. There is no `agent-modules`
executable, runtime, installer, network hook or required sibling plugin.
Use the repository's approved tools. Actual execution needs a capable
isolated host, a trusted language profile and an independent test harness.
If a prerequisite is absent, return the useful plan and name what was
not exercised. Instructions alone cannot enforce isolation. Substantial
shared fixtures belong in suite-installed applications or services,
never in this plugin or an implicit first-use download.
