---
applyTo: "**"
---
<!-- copilot-extension-instruction-projection {"applyTo":"**","bodySha256":"6451a6b2d742c5cfe5b95185082f173ae52d03f5270b322124ef6f0bdf5d5f71","customizationKind":"instructions","deliveryKind":"body","destination":".github/instructions/customizing-copilot/session-guidance-writers.instructions.md","plugin":"customizing-copilot@copilot-extensions","pluginVersion":"0.2.80-dev1","renderedBytes":2188,"schema":"copilot-extensions.instruction-projection","sourceId":"session-guidance-writers","template":"instructions/session-guidance-writers.instructions.md","templateBytes":1385,"templateSha256":"167db49bb1003160e85d8d7ba8d6b5eca518403aa33c2ef36248b86ceae5e2f8","version":1} -->


# Session-guidance writers are for computed facts

[owner: customizing-copilot]

When authoring or reviewing a plugin, add a `sessionStart` exact-session
guidance writer only for a fact that must be computed when the session starts,
such as a resolved command line, readiness or local state. Each writer ships
its own generated copy of the writer engine and depends on hook delivery, so do
not add one for static text.

Route static text by when it is needed:

- Static plugin-owned standing policy that must apply before any skill is
  chosen ships as a plugin rule (`rules/<topic>.mdc`, `alwaysApply: true`),
  loaded with the plugin. Use a declared static projection (`instructions/`
  template plus an `instruction-projections.json` entry) only when consuming
  repositories need a checked-in copy, such as hookless or non-plugin readers.
- Task-specific reference material (definitions, trigger phrases, procedures,
  plugin-internal paths) belongs in the owning skill, loaded on demand. A
  skill resolves its plugin root from its own base directory, not from
  hook-scoped variables such as `COPILOT_PLUGIN_ROOT`.

When a writer's output is entirely static, remove its hook, writer, emitters,
pointer projection and reviewed fallback, and move each part to the home
above. Use `reviewing-customizations` for the full session-guidance
conformance classes.

<!-- copilot-guidance-body-end:v1 {"bindingSha256":"7d51b7e2ade3e88cf6cfca62bd91ec29c3a173891c538380fea4b9f4bcde298c"} -->
