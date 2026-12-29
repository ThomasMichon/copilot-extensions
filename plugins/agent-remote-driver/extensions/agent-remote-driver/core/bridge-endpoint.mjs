// Bridge endpoint handling for the live-session extension, kept free of the
// extension's top-level joinSession() so it can be unit-tested.
//
// The bridge's address can change under a running session: a zero-downtime
// daemon redeploy moves its port (active.json follows), and a venue's forward
// can be re-plumbed onto the new port. So after a failed call, re-read the
// address and token and retry once if either changed, instead of talking to a
// dead port forever. Seen live: a CodeSpace session whose heartbeats stopped
// for good, and whose row expired, once its forward moved to the new port.

import { existsSync, lstatSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

function normalizeRootPath(raw) {
  const trimmed = String(raw || "").replace(/[\\/]+$/, "");
  return process.platform === "win32" ? trimmed.toLowerCase().replaceAll("/", "\\") : trimmed;
}

function isOrdinaryDirectory(path) {
  try {
    const info = lstatSync(path);
    return info.isDirectory() && !info.isSymbolicLink();
  } catch {
    return false;
  }
}

function isAbsentOrOrdinaryDirectory(path) {
  try {
    const info = lstatSync(path);
    return info.isDirectory() && !info.isSymbolicLink();
  } catch (error) {
    return error?.code === "ENOENT";
  }
}

function isAbsentPath(path) {
  try {
    lstatSync(path);
    return false;
  } catch (error) {
    return error?.code === "ENOENT";
  }
}

function readsNewFootprintSelector(selectorPath) {
  try {
    const info = lstatSync(selectorPath);
    if (!info.isFile() || info.isSymbolicLink() || info.size > 5) return false;
    const raw = readFileSync(selectorPath, "utf-8");
    return raw === "new" || raw === "new\n" || raw === "new\r\n";
  } catch {
    return false;
  }
}

export function resolveBridgeConfigDir({ env = process.env, homeDir = homedir() } = {}) {
  if (env.AGENT_BRIDGE_CONFIG_DIR) return env.AGENT_BRIDGE_CONFIG_DIR;
  if (env.AGENT_BRIDGE_INSTALL_DIR) return env.AGENT_BRIDGE_INSTALL_DIR;
  const home = String(homeDir || "");
  const context = String(env.COPILOT_EXTENSIONS_CONTEXT || "").trim();
  const agentHome = String(env.AGENT_HOME || "").trim();
  if (
    home && !context
    && (!agentHome || normalizeRootPath(agentHome) === normalizeRootPath(home))
  ) {
    const suite = join(home, ".copilot-extensions");
    const apps = join(suite, "apps");
    const appRoot = join(apps, "agent-bridge");
    if (
      isOrdinaryDirectory(suite)
      && readsNewFootprintSelector(join(suite, "install-footprint"))
      && isAbsentPath(join(suite, "marketplaces"))
      && isAbsentOrOrdinaryDirectory(apps)
      && isAbsentOrOrdinaryDirectory(appRoot)
    ) {
      return appRoot;
    }
  }
  return join(home, ".agent-bridge"); // marketplace-isolation: allow legacy-compatibility
}

export function resolveBridgeBaseUrl(configDir = resolveBridgeConfigDir()) {
  const host = "127.0.0.1";
  try {
    const p = join(configDir, "active.json");
    if (existsSync(p)) {
      const data = JSON.parse(readFileSync(p, "utf-8"));
      const port = data?.active?.port;
      if (port) return `http://${host}:${port}`;
    }
  } catch {
    /* fall through */
  }
  try {
    const p = join(configDir, "config.yaml");
    if (existsSync(p)) {
      const m = readFileSync(p, "utf-8").match(/^\s*port:\s*(\d+)/m);
      if (m) return `http://${host}:${m[1]}`;
    }
  } catch {
    /* fall through */
  }
  return `http://${host}:9280`;
}

export function resolveBridgeToken(configDir = resolveBridgeConfigDir()) {
  try {
    const p = join(configDir, "auth.yaml");
    if (existsSync(p)) {
      const m = readFileSync(p, "utf-8").match(/^\s*token:\s*(\S+)/m);
      if (m) return m[1].replace(/^["']|["']$/g, "");
    }
  } catch {
    /* ignore */
  }
  return null;
}

export function makeBridgeEndpoint({ resolveBase, resolveToken, fetchImpl, log, timeoutMs }) {
  const ep = { base: resolveBase(), token: resolveToken() };

  function refresh() {
    const base = resolveBase();
    const token = resolveToken();
    const changed = base !== ep.base || (token && token !== ep.token);
    if (changed) {
      log?.(`bridge endpoint changed: ${ep.base} -> ${base}`);
      ep.base = base;
      if (token) ep.token = token;
    }
    return changed;
  }

  async function call(method, path, body, options = {}) {
    const expectedBase = options?.expectedBase;
    if (expectedBase !== undefined && ep.base !== expectedBase) {
      throw new Error("bridge endpoint changed before negotiated request");
    }
    const callTimeout = options?.timeoutMs ?? timeoutMs;
    const extSignal = options?.signal;
    const makeSignal = () => {
      const timeoutSignal = AbortSignal.timeout(callTimeout);
      return extSignal && typeof AbortSignal.any === "function"
        ? AbortSignal.any([timeoutSignal, extSignal])
        : timeoutSignal;
    };
    const attempt = () => fetchImpl(`${ep.base}${path}`, {
      method,
      headers: {
        Authorization: `Bearer ${ep.token}`,
        ...(body ? { "Content-Type": "application/json" } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
      signal: makeSignal(),
    });
    try {
      const res = await attempt();
      // 401: a rotated token; 404/5xx: possibly a different daemon now owns the
      // address. Anything else is an answer from the right bridge.
      if (res.status !== 401 && res.status !== 404 && res.status < 500) return res;
      if (!refresh()) return res;
      if (options.retryOnRefresh === false) return res;
    } catch (e) {
      if (extSignal?.aborted || !refresh() || options.retryOnRefresh === false) throw e;
    }
    if (expectedBase !== undefined && ep.base !== expectedBase) {
      throw new Error("bridge endpoint changed during negotiated request");
    }
    return attempt();
  }

  return { ep, call, refresh };
}
