import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));

test("extension fallback port matches the canonical Python client default", () => {
  const source = readFileSync(join(here, "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"), "utf-8");
  assert.match(source, /return `http:\/\/\$\{host\}:9280`;/);
  assert.doesNotMatch(source, /9281/);
});

test("activateBridgeExtension skips live registration inside Bridge-owned ACP children", async () => {
  const { activateBridgeExtension } = await import(
    "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"
  );
  const prevAcp = process.env.AGENT_BRIDGE_ACP_SESSION;
  const prevHeaded = process.env.COPILOT_DRIVER_HEADED_CLIENT;
  const prevRemote = process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT;
  try {
    process.env.AGENT_BRIDGE_ACP_SESSION = "1";
    delete process.env.COPILOT_DRIVER_HEADED_CLIENT;
    delete process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT;
    let joined = 0;
    await activateBridgeExtension({
      joinSession: async () => {
        joined += 1;
        throw new Error("should not join in ACP mode");
      },
      pluginRoot: here,
    });
    assert.equal(joined, 0);

    // Headed interactive launches still activate even if a parent leaked AGENT_BRIDGE_ACP_SESSION.
    process.env.COPILOT_DRIVER_HEADED_CLIENT = "1";
    let headedJoined = 0;
    await assert.rejects(
      activateBridgeExtension({
        joinSession: async () => {
          headedJoined += 1;
          throw new Error("expected-headed-join");
        },
        pluginRoot: here,
      }),
      /expected-headed-join/,
    );
    assert.equal(headedJoined, 1);
  } finally {
    if (prevAcp === undefined) delete process.env.AGENT_BRIDGE_ACP_SESSION;
    else process.env.AGENT_BRIDGE_ACP_SESSION = prevAcp;
    if (prevHeaded === undefined) delete process.env.COPILOT_DRIVER_HEADED_CLIENT;
    else process.env.COPILOT_DRIVER_HEADED_CLIENT = prevHeaded;
    if (prevRemote === undefined) delete process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT;
    else process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT = prevRemote;
  }
});
