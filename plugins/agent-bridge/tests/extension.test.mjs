import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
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

test("activateBridgeExtension registers against migrated app-footprint daemon despite stale legacy active.json", async () => {
  const { activateBridgeExtension } = await import(
    "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"
  );
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-live-footprint-"));
  const received = { legacy: [], migrated: [] };
  const makeServer = (bucket) => new Promise((resolve) => {
    const server = createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => { body += chunk; });
      req.on("end", () => {
        bucket.push({ method: req.method, url: req.url, auth: req.headers.authorization, body });
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true }));
      });
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
  const legacySrv = await makeServer(received.legacy);
  const migratedSrv = await makeServer(received.migrated);
  const saved = {
    HOME: process.env.HOME,
    USERPROFILE: process.env.USERPROFILE,
    COPILOT_HOME: process.env.COPILOT_HOME,
    AGENT_HOME: process.env.AGENT_HOME,
    AGENT_BRIDGE_CONFIG_DIR: process.env.AGENT_BRIDGE_CONFIG_DIR,
    AGENT_BRIDGE_INSTALL_DIR: process.env.AGENT_BRIDGE_INSTALL_DIR,
    AGENT_BRIDGE_ACP_SESSION: process.env.AGENT_BRIDGE_ACP_SESSION,
    COPILOT_EXTENSIONS_CONTEXT: process.env.COPILOT_EXTENSIONS_CONTEXT,
    SESSION_ID: process.env.SESSION_ID,
  };
  try {
    const legacyDir = join(home, ".agent-bridge");
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    mkdirSync(legacyDir, { recursive: true });
    mkdirSync(appDir, { recursive: true });
    writeFileSync(join(legacyDir, "active.json"), JSON.stringify({ active: { port: legacySrv.port } }), "utf-8");
    writeFileSync(join(legacyDir, "auth.yaml"), 'token: "stale-legacy-tok"\n', "utf-8");
    writeFileSync(join(appDir, "active.json"), JSON.stringify({ active: { port: migratedSrv.port } }), "utf-8");
    writeFileSync(join(appDir, "auth.yaml"), 'token: "migrated-app-tok"\n', "utf-8");
    writeFileSync(join(suiteDir, "install-footprint"), "new\n", "utf-8");

    process.env.HOME = home;
    process.env.USERPROFILE = home;
    process.env.COPILOT_HOME = join(home, ".copilot");
    delete process.env.AGENT_HOME;
    delete process.env.AGENT_BRIDGE_CONFIG_DIR;
    delete process.env.AGENT_BRIDGE_INSTALL_DIR;
    delete process.env.AGENT_BRIDGE_ACP_SESSION;
    delete process.env.COPILOT_EXTENSIONS_CONTEXT;
    process.env.SESSION_ID = "migrated-session-1";

    await activateBridgeExtension({
      joinSession: async () => ({
        sessionId: "migrated-session-1",
        on: () => {},
        log: async () => {},
      }),
      pluginRoot: here,
    });

    const deadline = Date.now() + 5_000;
    while (
      !received.migrated.some((r) => r.method === "POST" && r.url === "/api/v1/live-sessions")
      && Date.now() < deadline
    ) {
      await new Promise((r) => setTimeout(r, 50));
    }

    const reg = received.migrated.find((r) => r.method === "POST" && r.url === "/api/v1/live-sessions");
    assert.ok(reg, "expected POST /api/v1/live-sessions on migrated app-footprint daemon");
    assert.equal(reg.auth, "Bearer migrated-app-tok");
    assert.equal(received.legacy.length, 0, "must not register against stale legacy daemon");
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await new Promise((r) => legacySrv.server.close(r));
    await new Promise((r) => migratedSrv.server.close(r));
    rmSync(home, { recursive: true, force: true });
  }
});
