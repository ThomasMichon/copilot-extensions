import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));

test("extension fallback port matches the canonical Python client default", () => {
  const source = readFileSync(join(here, "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"), "utf-8");
  assert.match(source, /return `http:\/\/\$\{host\}:9280`;/);
  assert.doesNotMatch(source, /9281/);
});

test("extension REPRESENT_TYPES forwards assistant.turn_start and idle signals", () => {
  const source = readFileSync(join(here, "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"), "utf-8");
  const match = source.match(/const REPRESENT_TYPES = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(match, "REPRESENT_TYPES definition not found");
  for (const eventType of ["assistant.turn_start", "assistant.turn_end", "assistant.idle", "session.idle"]) {
    assert.ok(match[1].includes(`"${eventType}"`), `REPRESENT_TYPES must include ${eventType}`);
  }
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
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-live-footprint-"));
  const emptyBin = join(home, "empty-bin");
  mkdirSync(emptyBin, { recursive: true });
  const received = { legacy: [], migrated: [] };
  let markRegistered;
  const registered = new Promise((resolve) => { markRegistered = resolve; });
  const makeServer = (bucket, { onRegister } = {}) => new Promise((resolve) => {
    const server = createServer((req, res) => {
      let body = "";
      req.on("data", (chunk) => { body += chunk; });
      req.on("end", () => {
        const entry = { method: req.method, url: req.url, auth: req.headers.authorization, body };
        bucket.push(entry);
        res.writeHead(200, { "Content-Type": "application/json" });
        if (req.method === "GET" && req.url === "/api/v1/execution-context") {
          res.end(JSON.stringify({ logical_machine: "fixture-machine" }));
          return;
        }
        res.end(JSON.stringify({ ok: true }));
        if (req.method === "POST" && req.url === "/api/v1/live-sessions") onRegister?.(entry);
      });
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
  const legacySrv = await makeServer(received.legacy);
  const migratedSrv = await makeServer(received.migrated, { onRegister: markRegistered });
  let child = null;
  try {
    const legacyDir = join(home, ".agent-bridge");
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    const sessionId = "migrated-session-1";
    const sessionDir = join(home, ".copilot", "session-state", sessionId);
    mkdirSync(legacyDir, { recursive: true });
    mkdirSync(appDir, { recursive: true });
    mkdirSync(sessionDir, { recursive: true });
    writeFileSync(join(legacyDir, "active.json"), JSON.stringify({ active: { port: legacySrv.port } }), "utf-8");
    writeFileSync(join(legacyDir, "auth.yaml"), 'token: "stale-legacy-tok"\n', "utf-8");
    writeFileSync(join(appDir, "active.json"), JSON.stringify({ active: { port: migratedSrv.port } }), "utf-8");
    writeFileSync(join(appDir, "auth.yaml"), 'token: "migrated-app-tok"\n', "utf-8");
    writeFileSync(join(suiteDir, "install-footprint"), "new\n", "utf-8");
    writeFileSync(
      join(sessionDir, "worktree-binding.json"),
      JSON.stringify({ sessionId, worktreeId: "wt-fixture", project: "fixture-project" }),
      "utf-8",
    );

    const extUrl = pathToFileURL(
      join(here, "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs"),
    ).href;
    const childEnv = {
      HOME: home,
      USERPROFILE: home,
      COPILOT_HOME: join(home, ".copilot"),
      PATH: emptyBin,
      SESSION_ID: sessionId,
      ...(process.platform === "win32"
        ? { SystemRoot: process.env.SystemRoot || "", ComSpec: process.env.ComSpec || "" }
        : {}),
    };
    const runnerScript = [
      `import { activateBridgeExtension } from ${JSON.stringify(extUrl)};`,
      `await activateBridgeExtension({`,
      `  joinSession: async () => ({ sessionId: ${JSON.stringify(sessionId)}, on: () => {}, log: async () => {} }),`,
      `  pluginRoot: ${JSON.stringify(here)},`,
      `});`,
      `setInterval(() => {}, 60_000);`,
    ].join("\n");

    child = spawn(process.execPath, ["--input-type=module", "-e", runnerScript], {
      cwd: home,
      env: childEnv,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    const childExit = new Promise((resolve) => child.once("exit", resolve));
    const timeout = new Promise((_, reject) => {
      const timer = setTimeout(() => reject(new Error("timed out waiting for migrated live-session registration")), 5_000);
      timer.unref?.();
    });
    const reg = await Promise.race([registered, timeout]);

    assert.ok(reg, "expected POST /api/v1/live-sessions on migrated app-footprint daemon");
    assert.equal(reg.auth, "Bearer migrated-app-tok");
    assert.equal(received.legacy.length, 0, "must not register against stale legacy daemon");

    // Force-terminate and await the fixture subprocess before tearing down servers so
    // POSIX SIGTERM handlers cannot keep the runner alive or run outside the fixture env.
    child.kill("SIGKILL");
    await childExit;
    child = null;
  } finally {
    if (child && child.exitCode === null && child.signalCode === null) {
      const exitWait = new Promise((resolve) => child.once("exit", resolve));
      child.kill("SIGKILL");
      await exitWait;
    }
    await new Promise((r) => legacySrv.server.close(r));
    await new Promise((r) => migratedSrv.server.close(r));
    rmSync(home, { recursive: true, force: true });
  }
});
