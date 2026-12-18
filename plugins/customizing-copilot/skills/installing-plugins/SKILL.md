---
name: installing-plugins
description: >
  Choose a Copilot plugin format, register a marketplace, or verify repository
  versus user activation without changing unrelated sessions.
  Trigger phrases include:
  - 'install a plugin'
  - 'enable a plugin'
  - 'enabledPlugins'
  - 'copilot plugin install'
  - 'plugin marketplace'
  - 'extraKnownMarketplaces'
  - 'repo plugins'
  - 'settings.json plugins'
  - 'local marketplace'
  - '.ai plugins'
  - 'directory source'
  - 'in-repo plugins'
---

# Install or enable a Copilot CLI plugin

**Authoring a package?** Start with [plugin formats](../../references/plugin-formats.md).
Use a root `plugin.json`. Choose Agent Plugins for portable skills and
MCP when supported; keep legacy Copilot paths when the package needs
them. `.claude-plugin` is compatibility, not the default template.

**Using a package?** Identify the source, client version, required
components and narrowest intended scope. Check `copilot plugin --help`,
`copilot help config` and the [CLI reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-plugin-reference).
Don't install globally to fix an unexplained discovery failure.

## Decide the scope first

- **Trusted local trial:** `copilot --plugin-dir ./my-plugin plugin list --json`
  mounts the candidate for this invocation, not future sessions. Use the
  same mount when exercising it. Inspect its contents before loading code.
- **Shared project:** declare the marketplace and activation in the
  repository's `.github/copilot/settings.json`. This is the default for a
  project capability. A separate user install would broaden the scope.
- **Local project choice:** inspect `.github/copilot/settings.local.json`
  separately from shared settings. Respect explicit opt-outs and managed
  policy; do not rewrite them to make a plugin appear.
- **Intentional user-wide installation:** only for a capability wanted
  across projects. Use `copilot plugin marketplace add owner/repo` if needed,
  then `copilot plugin install name@marketplace`. Managed allowlists apply.

## Register at repo scope

For a GitHub marketplace, merge these entries into existing settings:

```json
{
  "extraKnownMarketplaces": {
    "example-tools": {
      "source": { "source": "github", "repo": "owner/example-tools" }
    }
  },
  "enabledPlugins": { "release-tools@example-tools": true }
}
```

### The `.ai` local marketplace

For a directory marketplace in this repository use the following **instead**.
The marketplace name must match the catalog. Use the same entry IDs across
machines; no per-machine absolute registration.

```json
{
  "extraKnownMarketplaces": {
    "example-tools": { "source": { "source": "directory", "path": "./.ai" } }
  },
  "enabledPlugins": { "release-tools@example-tools": true }
}
```

The directory alone does nothing. Check `.ai/.github/plugin/marketplace.json`
and its declared relative sources, or the existing supported catalog location.
Directory-source path plugins load from the source tree. Start a new
session or use `/restart` to pick up edits; don't install a second copy.

## Verify the intended consumer

1. Check the effective folder and trust. Repository settings require
   trust. An ACP session cannot answer an interactive trust prompt; check
   persisted trust for its actual working directory. Never silently grant it.
2. Distinguish marketplace availability, installed inventory, user
   activation and repository activation. `false` is an explicit choice,
   not an absent key. Managed policy wins. The order of `enabledPlugins`
   is not a hook priority mechanism.
3. Check `copilot plugin list --json`, then `/env` and the relevant
   component in a fresh target session. Check hooks, extensions and
   agents separately; behavior can differ across interactive, headless,
   ACP and cloud hosts. An installed record or enabled skill doesn't
   prove extension attachment or that startup ran.
4. Run one safe operation. For a scoped change check an unrelated project
   did not gain activation. If a required component is missing, report
   the client, scope and failed boundary, not an automatic global fallback.

Check `copilot help extensions` separately. CLI 1.0.129-2 documents
experimental and approval gates and skips project extensions by default
in prompt mode. That is not a blanket claim about all plugin payloads.
Earlier hosts have ignored repository activation for session extensions
or headless launches. Verify the target version and launch path before
depending on either; user activation is a separate, deliberate choice.
Keep minimal repository-owned safety and publication gates where plugins
may not load. Do not remove them without verified equivalent coverage.

## Inspect or narrow activation safely

The bundled helper inspects declarations, **not** effective host loading.
It reads user `config.json` inventory and `settings.json` activation,
repository settings and local overlays. It fails on malformed inputs.

```text
python <skill-directory>/scripts/plugin-activation.py inspect release-tools@example-tools --repo <repo>
python <skill-directory>/scripts/plugin-activation.py remove-user-activation release-tools@example-tools
```

The second command previews removal. Only after approval, repeat with
`--apply`. It removes the selected user activation, sets the matching
inventory record's legacy `enabled` flag to false, and preserves installed
payloads, marketplace registration, repository settings, trust and other
entries. Verify effective activation again in both scopes.

## Payload vs runtime

Plugin refresh is not runtime installation. Follow the owning package's
supported installation or update path for any external app, CLI or service.
Respect managed release selection. Verify the running version and readiness;
never bootstrap a missing runtime from a discovery hook. For plugin-owned
policy and computed facts use `authoring-skills`, not an installer-written
instruction copy.
