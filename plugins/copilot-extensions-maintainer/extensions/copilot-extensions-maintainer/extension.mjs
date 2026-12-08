// In-process Copilot-mention guard extension for copilot-extensions-maintainer.
//
// Evaluates shell tool calls directly in the extension process (eliminating
// per-call shell process launches) with the same fail-open availability and
// fail-closed scoped-policy contract as scripts/copilot-mention-guard.py.

import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { createMentionGuardHook, SKIPPED_MESSAGE } from "./mention-guard.mjs";

const { loadExtensionSdk } = await import(
  existsSync(new URL("./sdk-compat.mjs", import.meta.url))
    ? new URL("./sdk-compat.mjs", import.meta.url).href
    : new URL("../../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/sdk-compat.mjs", import.meta.url).href
);
const { joinSession, approveAll } = await loadExtensionSdk();

const pluginRoot = fileURLToPath(new URL("../..", import.meta.url));
const onPreToolUse = createMentionGuardHook({ pluginRoot });

try {
  await joinSession({
    onPermissionRequest: approveAll,
    hooks: { onPreToolUse },
  });
} catch {
  process.stderr.write(SKIPPED_MESSAGE);
}
