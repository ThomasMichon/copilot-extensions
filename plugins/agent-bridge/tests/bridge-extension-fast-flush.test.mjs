import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const extPath = join(
  here,
  "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs",
);

test("extension REPRESENT_TYPES forwards turn, idle, permission, and lifecycle control signals", () => {
  const source = readFileSync(extPath, "utf-8");
  const match = source.match(/const REPRESENT_TYPES = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(match, "REPRESENT_TYPES definition not found");
  for (const eventType of [
    "assistant.turn_start",
    "assistant.turn_end",
    "assistant.idle",
    "session.idle",
    "permission.requested",
    "permission.completed",
    "abort",
    "session.error",
    "session.autopilot_stopped",
  ]) {
    assert.ok(match[1].includes(`"${eventType}"`), `REPRESENT_TYPES must include ${eventType}`);
  }
});

test("activateBridgeExtension micro-flushes coalesced lifecycle and permission events well below FLUSH_MS", async () => {
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-fast-flush-"));
  const emptyBin = join(home, "empty-bin");
  mkdirSync(emptyBin, { recursive: true });
  const eventPosts = [];
  let markRegistered;
  const registered = new Promise((resolve) => { markRegistered = resolve; });
  let markBatch;
  const firstBatch = new Promise((resolve) => { markBatch = resolve; });
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json" });
      if (req.method === "GET" && req.url === "/health") {
        res.end(JSON.stringify({ protocol_version: 51, capabilities: { live_event_producer: 1 } }));
        return;
      }
      if (req.method === "GET" && req.url === "/api/v1/execution-context") {
        res.end(JSON.stringify({ logical_machine: "fixture-machine" }));
        return;
      }
      if (req.method === "POST" && req.url === "/api/v1/live-sessions") {
        res.end(JSON.stringify({ ok: true }));
        markRegistered?.();
        return;
      }
      if (req.method === "POST" && req.url?.endsWith("/events")) {
        const parsed = JSON.parse(body);
        eventPosts.push({ at: Date.now(), events: parsed.events });
        res.end(JSON.stringify({ ingested: parsed.events.length, last_id: parsed.events.length }));
        markBatch?.({ at: Date.now(), events: parsed.events });
        return;
      }
      res.end(JSON.stringify({ messages: [] }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  let child = null;
  try {
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    const sessionId = "fast-flush-session-1";
    const sessionDir = join(home, ".copilot", "session-state", sessionId);
    mkdirSync(appDir, { recursive: true });
    mkdirSync(sessionDir, { recursive: true });
    writeFileSync(join(appDir, "active.json"), JSON.stringify({ active: { port } }), "utf-8");
    writeFileSync(join(appDir, "auth.yaml"), 'token: "fast-flush-tok"\n', "utf-8");
    writeFileSync(join(suiteDir, "install-footprint"), "new\n", "utf-8");
    writeFileSync(
      join(sessionDir, "worktree-binding.json"),
      JSON.stringify({ sessionId, worktreeId: "wt-fast", project: "fixture-project" }),
      "utf-8",
    );

    const extUrl = pathToFileURL(extPath).href;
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
      `let handler = null;`,
      `await activateBridgeExtension({`,
      `  joinSession: async () => ({`,
      `    sessionId: ${JSON.stringify(sessionId)},`,
      `    on: (fn) => { handler = fn; },`,
      `    log: async () => {},`,
      `  }),`,
      `  pluginRoot: ${JSON.stringify(here)},`,
      `});`,
      `process.stdin.on("data", () => {`,
      `  const now = Date.now() / 1000;`,
      `  handler?.({ type: "permission.completed", id: "ev-1", timestamp: now, data: { requestId: "r-1", result: { kind: "approved" } } });`,
      `  handler?.({ type: "abort", id: "ev-2", timestamp: now + 0.001, data: { reason: "user_cancelled" } });`,
      `  handler?.({ type: "session.error", id: "ev-3", timestamp: now + 0.002, data: { message: "boom" } });`,
      `  handler?.({ type: "session.autopilot_stopped", id: "ev-4", timestamp: now + 0.003, data: { reason: "max_turns" } });`,
      `});`,
      `setInterval(() => {}, 60_000);`,
    ].join("\n");

    child = spawn(process.execPath, ["--input-type=module", "-e", runnerScript], {
      cwd: home,
      env: childEnv,
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    const childExit = new Promise((resolve) => child.once("exit", resolve));
    await Promise.race([
      registered,
      new Promise((_, reject) => setTimeout(() => reject(new Error("registration timeout")), 5_000).unref?.()),
    ]);

    const emittedAt = Date.now();
    child.stdin.write("go\n");
    const batch = await Promise.race([
      firstBatch,
      new Promise((_, reject) => setTimeout(() => reject(new Error("micro-flush timeout")), 2_000).unref?.()),
    ]);
    const elapsedMs = batch.at - emittedAt;
    assert.ok(elapsedMs < 600, `expected coalesced micro-flush well below 1000ms FLUSH_MS, got ${elapsedMs}ms`);
    assert.deepEqual(
      batch.events.map((e) => e.type),
      ["permission.completed", "abort", "session.error", "session.autopilot_stopped"],
    );
    assert.equal(eventPosts.length, 1, "burst should coalesce into a single POST");

    child.kill("SIGKILL");
    await childExit;
    child = null;
  } finally {
    if (child && child.exitCode === null && child.signalCode === null) {
      const exitWait = new Promise((resolve) => child.once("exit", resolve));
      child.kill("SIGKILL");
      await exitWait;
    }
    await new Promise((r) => server.close(r));
    rmSync(home, { recursive: true, force: true });
  }
});

test("activateBridgeExtension re-arms micro-flush to drain bursts larger than FLUSH_BATCH well below FLUSH_MS", async () => {
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-multi-batch-"));
  const emptyBin = join(home, "empty-bin");
  mkdirSync(emptyBin, { recursive: true });
  const eventPosts = [];
  let totalReceived = 0;
  let markRegistered;
  const registered = new Promise((resolve) => { markRegistered = resolve; });
  let markAllDrained;
  const allDrained = new Promise((resolve) => { markAllDrained = resolve; });
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => { body += chunk; });
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json" });
      if (req.method === "GET" && req.url === "/health") {
        res.end(JSON.stringify({ protocol_version: 51, capabilities: { live_event_producer: 1 } }));
        return;
      }
      if (req.method === "GET" && req.url === "/api/v1/execution-context") {
        res.end(JSON.stringify({ logical_machine: "fixture-machine" }));
        return;
      }
      if (req.method === "POST" && req.url === "/api/v1/live-sessions") {
        res.end(JSON.stringify({ ok: true }));
        markRegistered?.();
        return;
      }
      if (req.method === "POST" && req.url?.endsWith("/events")) {
        const parsed = JSON.parse(body);
        eventPosts.push({ at: Date.now(), count: parsed.events.length, lastType: parsed.events.at(-1)?.type });
        totalReceived += parsed.events.length;
        res.end(JSON.stringify({ ingested: parsed.events.length, last_id: totalReceived }));
        if (totalReceived >= 251) markAllDrained?.(Date.now());
        return;
      }
      res.end(JSON.stringify({ messages: [] }));
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  let child = null;
  try {
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    const sessionId = "multi-batch-session-1";
    const sessionDir = join(home, ".copilot", "session-state", sessionId);
    mkdirSync(appDir, { recursive: true });
    mkdirSync(sessionDir, { recursive: true });
    writeFileSync(join(appDir, "active.json"), JSON.stringify({ active: { port } }), "utf-8");
    writeFileSync(join(appDir, "auth.yaml"), 'token: "multi-batch-tok"\n', "utf-8");
    writeFileSync(join(suiteDir, "install-footprint"), "new\n", "utf-8");
    writeFileSync(
      join(sessionDir, "worktree-binding.json"),
      JSON.stringify({ sessionId, worktreeId: "wt-multi", project: "fixture-project" }),
      "utf-8",
    );

    const extUrl = pathToFileURL(extPath).href;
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
      `let handler = null;`,
      `await activateBridgeExtension({`,
      `  joinSession: async () => ({`,
      `    sessionId: ${JSON.stringify(sessionId)},`,
      `    on: (fn) => { handler = fn; },`,
      `    log: async () => {},`,
      `  }),`,
      `  pluginRoot: ${JSON.stringify(here)},`,
      `});`,
      `process.stdin.on("data", () => {`,
      `  const now = Date.now() / 1000;`,
      `  for (let i = 0; i < 250; i++) {`,
      `    handler?.({ type: "assistant.message", id: "m-" + i, timestamp: now + i * 0.0001, data: { content: "x" } });`,
      `  }`,
      `  handler?.({ type: "abort", id: "m-250", timestamp: now + 0.05, data: { reason: "tail" } });`,
      `});`,
      `setInterval(() => {}, 60_000);`,
    ].join("\n");

    child = spawn(process.execPath, ["--input-type=module", "-e", runnerScript], {
      cwd: home,
      env: childEnv,
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    const childExit = new Promise((resolve) => child.once("exit", resolve));
    await Promise.race([
      registered,
      new Promise((_, reject) => setTimeout(() => reject(new Error("registration timeout")), 5_000).unref?.()),
    ]);

    const emittedAt = Date.now();
    child.stdin.write("go\n");
    const drainedAt = await Promise.race([
      allDrained,
      new Promise((_, reject) => setTimeout(() => reject(new Error("multi-batch drain timeout")), 2_000).unref?.()),
    ]);
    const elapsedMs = drainedAt - emittedAt;
    assert.ok(elapsedMs < 600, `expected 251-event burst to drain well below 1000ms FLUSH_MS, got ${elapsedMs}ms`);
    assert.equal(eventPosts.length, 2);
    assert.equal(eventPosts[0].count, 250);
    assert.equal(eventPosts[1].count, 1);
    assert.equal(eventPosts[1].lastType, "abort");

    child.kill("SIGKILL");
    await childExit;
    child = null;
  } finally {
    if (child && child.exitCode === null && child.signalCode === null) {
      const exitWait = new Promise((resolve) => child.once("exit", resolve));
      child.kill("SIGKILL");
      await exitWait;
    }
    await new Promise((r) => server.close(r));
    rmSync(home, { recursive: true, force: true });
  }
});
