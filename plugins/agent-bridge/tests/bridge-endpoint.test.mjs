import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  makeBridgeEndpoint,
  resolveBridgeBaseUrl,
  resolveBridgeConfigDir,
  resolveBridgeToken,
} from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/bridge-endpoint.mjs";

function setup({ bases, tokens = ["tok"], responses }) {
  const seen = [];
  let b = 0;
  let t = 0;
  const ep = makeBridgeEndpoint({
    resolveBase: () => bases[Math.min(b++, bases.length - 1)],
    resolveToken: () => tokens[Math.min(t++, tokens.length - 1)],
    fetchImpl: async (url, opts) => {
      seen.push({ url, auth: opts.headers.Authorization });
      const next = responses.shift();
      if (next instanceof Error) throw next;
      return { status: next, ok: next < 300 };
    },
    log: () => {},
    timeoutMs: 1000,
  });
  return { ep, seen };
}

test("a moved port is picked up from active.json and the call retried once", async () => {
  const { ep, seen } = setup({
    bases: ["http://127.0.0.1:57577", "http://127.0.0.1:58008"],
    responses: [new TypeError("fetch failed"), 200],
  });
  const res = await ep.call("POST", "/api/v1/live-sessions", { session_id: "s" });
  assert.equal(res.status, 200);
  assert.deepEqual(seen.map((s) => s.url), [
    "http://127.0.0.1:57577/api/v1/live-sessions",
    "http://127.0.0.1:58008/api/v1/live-sessions",
  ]);
  assert.equal(ep.ep.base, "http://127.0.0.1:58008");
});

test("an unchanged endpoint is not retried: the failure surfaces as before", async () => {
  const { ep, seen } = setup({
    bases: ["http://127.0.0.1:1"],
    responses: [new TypeError("fetch failed")],
  });
  await assert.rejects(ep.call("GET", "/x"));
  assert.equal(seen.length, 1);
});

test("a negotiated event request is never replayed on a moved Bridge", async () => {
  const older = "http://127.0.0.1:1";
  const newer = "http://127.0.0.1:2";
  const { ep, seen } = setup({ bases: [older, newer], responses: [503, 200] });
  await assert.rejects(ep.call("POST", "/events", {}, { expectedBase: older }), /endpoint changed/);
  assert.deepEqual(seen.map((entry) => entry.url), [`${older}/events`]);
  const health = await ep.call("GET", "/health");
  assert.equal(health.status, 200);
  assert.equal(seen.at(-1).url, `${newer}/health`);
});

test("a rotated token (401) is re-read and the call retried with it", async () => {
  const { ep, seen } = setup({
    bases: ["http://127.0.0.1:1"],
    tokens: ["old", "new"],
    responses: [401, 200],
  });
  const res = await ep.call("GET", "/x");
  assert.equal(res.status, 200);
  assert.deepEqual(seen.map((s) => s.auth), ["Bearer old", "Bearer new"]);
});

test("an attempted replay is not repeated even when authentication refreshes", async () => {
  const base = "http://127.0.0.1:1";
  const { ep, seen } = setup({ bases: [base], tokens: ["before", "after"], responses: [503, 200] });
  const response = await ep.call("POST", "/events?replay=true", {},
    { expectedBase: base, retryOnRefresh: false });
  assert.equal(response.status, 503);
  assert.equal(seen.length, 1);
  assert.equal(ep.ep.token, "after");
});

test("ordinary answers from the right bridge are returned without re-resolving", async () => {
  const { ep, seen } = setup({ bases: ["http://127.0.0.1:1", "http://127.0.0.1:2"], responses: [409] });
  const res = await ep.call("POST", "/messages", {});
  assert.equal(res.status, 409);
  assert.equal(seen.length, 1);
  assert.equal(ep.ep.base, "http://127.0.0.1:1");
});

function writeBridgeFiles(root, { port, token }) {
  mkdirSync(root, { recursive: true });
  writeFileSync(join(root, "active.json"), JSON.stringify({ active: { port } }), "utf-8");
  writeFileSync(join(root, "auth.yaml"), `token: "${token}"\n`, "utf-8");
}

test("migrated app-footprint selector resolves apps/agent-bridge even with stale legacy active.json", () => {
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-footprint-"));
  try {
    const legacyDir = join(home, ".agent-bridge");
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    writeBridgeFiles(legacyDir, { port: 57001, token: "stale-legacy-token" });
    writeBridgeFiles(appDir, { port: 58002, token: "live-app-token" });

    // Legacy mode (absent or legacy selector) uses ~/.agent-bridge even if apps/ exists.
    assert.equal(resolveBridgeConfigDir({ env: {}, homeDir: home }), legacyDir);
    assert.equal(resolveBridgeBaseUrl(resolveBridgeConfigDir({ env: {}, homeDir: home })), "http://127.0.0.1:57001");
    assert.equal(resolveBridgeToken(resolveBridgeConfigDir({ env: {}, homeDir: home })), "stale-legacy-token");

    for (const selector of ["legacy", "legacy\n", "NEW\n", "new \n"]) {
      writeFileSync(join(suiteDir, "install-footprint"), selector, "utf-8");
      assert.equal(resolveBridgeConfigDir({ env: {}, homeDir: home }), legacyDir);
    }

    // Migrated app-footprint selector resolves apps/agent-bridge over stale legacy files.
    for (const selector of ["new", "new\n", "new\r\n"]) {
      writeFileSync(join(suiteDir, "install-footprint"), selector, "utf-8");
      const resolved = resolveBridgeConfigDir({ env: {}, homeDir: home });
      assert.equal(resolved, appDir);
      assert.equal(resolveBridgeBaseUrl(resolved), "http://127.0.0.1:58002");
      assert.equal(resolveBridgeToken(resolved), "live-app-token");
    }

    // Explicit env overrides retain precedence over the footprint selector.
    const explicitConfig = join(home, "custom-config");
    const explicitInstall = join(home, "custom-install");
    assert.equal(
      resolveBridgeConfigDir({
        env: { AGENT_BRIDGE_CONFIG_DIR: explicitConfig, AGENT_BRIDGE_INSTALL_DIR: explicitInstall },
        homeDir: home,
      }),
      explicitConfig,
    );
    assert.equal(
      resolveBridgeConfigDir({
        env: { AGENT_BRIDGE_INSTALL_DIR: explicitInstall },
        homeDir: home,
      }),
      explicitInstall,
    );

    // Explicit marketplace context, foreign AGENT_HOME, or marketplaces dir stay off app-footprint.
    assert.equal(
      resolveBridgeConfigDir({ env: { COPILOT_EXTENSIONS_CONTEXT: "/ctx/install.json" }, homeDir: home }),
      legacyDir,
    );
    assert.equal(
      resolveBridgeConfigDir({ env: { AGENT_HOME: join(home, "other-home") }, homeDir: home }),
      legacyDir,
    );
    mkdirSync(join(suiteDir, "marketplaces"), { recursive: true });
    assert.equal(resolveBridgeConfigDir({ env: {}, homeDir: home }), legacyDir);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});

test("live endpoint refresh follows footprint migrate and rollback without restarting", async () => {
  const home = mkdtempSync(join(tmpdir(), "bridge-ext-follow-"));
  try {
    const legacyDir = join(home, ".agent-bridge");
    const suiteDir = join(home, ".copilot-extensions");
    const appDir = join(suiteDir, "apps", "agent-bridge");
    writeBridgeFiles(legacyDir, { port: 57011, token: "legacy-token" });
    writeBridgeFiles(appDir, { port: 58022, token: "migrated-token" });

    const seen = [];
    const responses = [200, new TypeError("fetch failed"), 200, new TypeError("fetch failed"), 200];
    const ep = makeBridgeEndpoint({
      resolveBase: () => resolveBridgeBaseUrl(resolveBridgeConfigDir({ env: {}, homeDir: home })),
      resolveToken: () => resolveBridgeToken(resolveBridgeConfigDir({ env: {}, homeDir: home })),
      fetchImpl: async (url, opts) => {
        seen.push({ url, auth: opts.headers.Authorization });
        const next = responses.shift();
        if (next instanceof Error) throw next;
        return { status: next, ok: next < 300 };
      },
      log: () => {},
      timeoutMs: 1000,
    });

    // Starts on legacy footprint.
    let res = await ep.call("POST", "/api/v1/live-sessions", { session_id: "s1" });
    assert.equal(res.status, 200);
    assert.equal(ep.ep.base, "http://127.0.0.1:57011");

    // Host migrates to app footprint while session stays alive.
    writeFileSync(join(suiteDir, "install-footprint"), "new\n", "utf-8");
    res = await ep.call("POST", "/api/v1/live-sessions", { session_id: "s1" });
    assert.equal(res.status, 200);
    assert.equal(ep.ep.base, "http://127.0.0.1:58022");
    assert.equal(ep.ep.token, "migrated-token");

    // Host rolls back to legacy footprint.
    writeFileSync(join(suiteDir, "install-footprint"), "legacy\n", "utf-8");
    res = await ep.call("POST", "/api/v1/live-sessions", { session_id: "s1" });
    assert.equal(res.status, 200);
    assert.equal(ep.ep.base, "http://127.0.0.1:57011");
    assert.equal(ep.ep.token, "legacy-token");

    assert.deepEqual(seen, [
      { url: "http://127.0.0.1:57011/api/v1/live-sessions", auth: "Bearer legacy-token" },
      { url: "http://127.0.0.1:57011/api/v1/live-sessions", auth: "Bearer legacy-token" },
      { url: "http://127.0.0.1:58022/api/v1/live-sessions", auth: "Bearer migrated-token" },
      { url: "http://127.0.0.1:58022/api/v1/live-sessions", auth: "Bearer migrated-token" },
      { url: "http://127.0.0.1:57011/api/v1/live-sessions", auth: "Bearer legacy-token" },
    ]);
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});
