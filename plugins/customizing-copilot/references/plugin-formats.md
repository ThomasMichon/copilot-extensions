# Choose the plugin format before laying out files

For [plugin activation](../skills/installing-plugins/SKILL.md) or
[skill authoring](../skills/authoring-skills/SKILL.md). Start with the
target clients and the components they must load. A catalog lists packages;
it does not select the format of each package.

## Share skills or MCP across compatible clients

Use Agent Plugins when the target versions support it. A minimal **root**
`plugin.json` for the portable 1.0 format:

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "release-tools",
  "description": "Draft release notes from a selected revision range."
}
```

```text
release-tools/
  plugin.json
  skills/draft-notes/SKILL.md
  mcp.json                         optional
  com.github.copilot/              optional, Copilot CLI only
    agents/reviewer.agent.md
    commands/
    rules/
    hooks/hooks.json
    lsp.json
```

Portable skills are immediate children of `skills/`. No root `SKILL.md`
fallback. Root `mcp.json` needs the matching MCP schema (for this example
`https://agent-plugins.org/schemas/1.0.0/mcp.schema.json`). Do not add
legacy path fields: the top-level schema is closed. `extensions` is a map
of namespaced **data**, not a list of JavaScript extension paths. Other
clients need not support Copilot's namespace.

The [CLI reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-plugin-reference#pluginjson)
also recognizes the exact 1.1.0 schema URL. Check the supported version
floor of **each** consumer before using it. Unsupported Agent Plugins
versions are rejected, not an invitation to rely on legacy fallback.

## Maintain a Copilot-specific plugin

Use the documented **legacy Copilot** format for configurable component
paths or existing suite packages. Example root `plugin.json`:

```json
{
  "name": "release-tools",
  "description": "Draft and review release notes.",
  "skills": "skills/",
  "agents": "agents/",
  "hooks": "hooks.json",
  "mcpServers": ".mcp.json"
}
```

Include only components you ship. Here `agents/reviewer.agent.md`,
`rules/<topic>.mdc`, `hooks.json` and `.mcp.json` are in the plugin's
own tree, not a client namespace. These are the conventions assumed by
the suite's existing rule and scanner checks. For this marketplace keep
packages with rules, agents, hooks or runtime contracts on the legacy
layout until their validators and consumers support namespaced equivalents.
Do **not** add a schema
to convert an existing package in place: the same files can stop loading.
Keep extension, runtime and packaging contracts with their owners.

## Publish and verify

For a new GitHub marketplace prefer `.github/plugin/marketplace.json`
relative to the marketplace root, with sources relative to that root:

```json
{
  "name": "example-tools",
  "owner": { "name": "Example maintainers" },
  "plugins": [
    { "name": "release-tools", "source": "./plugins/release-tools", "description": "Draft release notes." }
  ]
}
```

Use a stable `release-tools@example-tools` identity. For a directory
marketplace rooted at `.ai`, that means `.ai/.github/plugin/marketplace.json`
and `.ai/plugins/release-tools/plugin.json`. `.ai` is a convention, not
automatic discovery. `.claude-plugin/` manifests are a **compatibility**
option, not a requirement. Don't duplicate manifests or change existing
IDs for cosmetics. A recognized root Agent Plugins manifest takes precedence.

For a trusted candidate, `copilot --plugin-dir ./plugins/release-tools plugin list --json`
checks the external mount without installing it. Check the external row,
not a same-named installed copy. In a fresh session with that mount inspect
`/env`, `/skills list`, `/agent`, `/instructions` and `/mcp` as applicable.
Exercise the intended operation in an isolated fixture; check a missing
or disabled component too. Verify marketplace discovery separately from
a direct mount, and runtime readiness separately from both. Honor managed
policy. Neither a scanner pass nor a catalog listing proves client support.

Sources: [Creating a CLI plugin](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/plugins-creating),
[cross-client reference](https://docs.github.com/en/copilot/reference/plugin-and-marketplace-reference),
[publishing a marketplace](https://docs.github.com/en/copilot/how-tos/copilot-on-github/customize-copilot/create-and-share-plugin-marketplaces).
