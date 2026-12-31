import { spawn } from "node:child_process";
import { closeSync, constants as fsConstants, fstatSync, lstatSync, openSync, readSync, statSync } from "node:fs";
import { connect as netConnect } from "node:net";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";

// Same tool set as the hooks.json postToolUse matcher; SDK hooks fire for every tool.
export const RESIDENT_POST_TOOLS = new Set([
  "create", "edit", "str_replace", "str_replace_editor", "str_replace_based_edit_tool",
  "write", "write_file", "insert", "apply_patch", "new_file", "multi_edit",
  "bash", "sh", "shell", "powershell", "pwsh", "cmd", "run", "run_command",
  "execute", "exec", "terminal",
]);
export const CAPABILITY = "native-tool-policy-v1";
export const BUDGET_MS = 500;
// One ceiling per dispatch covers IPC, the POSIX fallback and its cleanup.
const CALLBACK_BUDGET_MS = 2000;
const CLEANUP_RESERVE_MS = 250;
// Within that reserve: SIGTERM, SIGKILL after the grace, then give up waiting for exit.
const KILL_GRACE_MS = 100;
const REAP_MS = 200;
const MESSAGE_LIMIT = 65536;
const LOCK_LIMIT = 16384;
export const FORWARDED = [
  "AGENT_WORKTREES_NUDGE", "AGENT_WORKTREES_AGENDA_NUDGE",
  "AGENT_WORKTREES_NUDGE_CALLS", "AGENT_WORKTREES_NUDGE_MINUTES",
  "AGENT_WORKTREES_STATELESS_GUARD", "CROSS_REPO_GUARD", "CROSS_REPO_GUARD_MODE",
  "ANCHOR_WRITE_GUARD", "ANCHOR_WRITE_GUARD_MODE", "PR_SUPERSEDE_GUARD", "PR_SUPERSEDE_GUARD_MODE",
];
export const REFUSALS = new Set([
  "admission-closed", "deadline-expired", "lifecycle-priority", "state-lock-busy",
  "lifecycle-runway", "governance-deferred", "invalid-native-policy-request", "superseded",
]);
const UNAVAILABLE =
  "selected native resident unavailable; advisory/accounting completion is unconfirmed; " +
  "no local fallback or retry was run";
const decoder = new TextDecoder("utf-8", { fatal: true });
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);

export class Unavailable extends Error {}

function stamp(info) {
  return [info.dev, info.ino, info.size, info.mtimeNs, info.ctimeNs].join(":");
}

function unlinkedAncestors(path) {
  // Mirrors the command transport: the rendezvous path may not traverse links.
  let current = resolve(path);
  for (let depth = 0; depth < 128; depth++) {
    try {
      if (lstatSync(current).isSymbolicLink()) throw new Unavailable("linked-runtime-root");
    } catch (error) {
      if (error instanceof Unavailable) throw error;
      if (error?.code !== "ENOENT") throw new Unavailable("runtime-root-unavailable");
    }
    const parent = dirname(current);
    if (parent === current) return;
    current = parent;
  }
  throw new Unavailable("runtime-root-unavailable");
}

// Reads at most limit + 1 bytes, so a lock that grows after lstat is never fully allocated.
export function readBounded(path, limit) {
  const fd = openSync(path, fsConstants.O_RDONLY | (fsConstants.O_NOFOLLOW ?? 0) |
    (fsConstants.O_NONBLOCK ?? 0));
  try {
    const opened = fstatSync(fd, { bigint: true });
    const buffer = Buffer.alloc(limit + 1);
    let count = 0;
    while (opened.isFile() && count < buffer.length) {
      const read = readSync(fd, buffer, count, buffer.length - count, null);
      if (read === 0) break;
      count += read;
    }
    return { opened, bytes: buffer.subarray(0, count) };
  } finally {
    closeSync(fd);
  }
}

// Mirrors the command wrappers, which start in the home directory: Windows hooks
// discover the monitor under AGENT_HOME (a relative override resolves against
// home), while hook_client.py always discovers it under home.
export function resolveDiscoveryHome(environment, platform = process.platform, home = homedir()) {
  if (platform !== "win32") return home;
  const override = environment.AGENT_HOME?.trim();
  return override ? resolve(home, override) : home;
}

export function readLock(discoveryHome) {
  const runtime = join(discoveryHome, ".agent-worktrees");
  if (!isAbsolute(runtime)) throw new Unavailable("runtime-root-unavailable");
  const path = join(runtime, "status-monitor.lock");
  if (process.platform === "win32") unlinkedAncestors(path);
  for (let attempt = 0; attempt < 2; attempt++) {
    let before;
    try { before = lstatSync(path, { bigint: true }); }
    catch { throw new Unavailable("rendezvous-unavailable"); }
    if (!before.isFile() || before.isSymbolicLink() || before.size > BigInt(LOCK_LIMIT)) {
      throw new Unavailable("rendezvous-unavailable");
    }
    let text;
    try {
      const { opened, bytes } = readBounded(path, LOCK_LIMIT);
      const after = lstatSync(path, { bigint: true });
      if (!opened.isFile() || opened.dev !== before.dev || opened.ino !== before.ino ||
          bytes.length > LOCK_LIMIT || stamp(before) !== stamp(after)) continue;
      text = decoder.decode(bytes);
    } catch { throw new Unavailable("rendezvous-unavailable"); }
    try { return JSON.parse(text); }
    catch { throw new Unavailable("rendezvous-unavailable"); }
  }
  throw new Unavailable("rendezvous-unavailable");
}

export function endpointOf(lock) {
  const match = object(lock) && typeof lock.hook_endpoint === "string" ?
    /^127\.0\.0\.1:([0-9]+)$/.exec(lock.hook_endpoint) : null;
  const port = match ? Number(match[1]) : 0;
  if (!match || lock.hook_transport !== "tcp" ||
      typeof lock.hook_token !== "string" || !lock.hook_token ||
      typeof lock.hook_generation !== "string" || !lock.hook_generation ||
      !Array.isArray(lock.hook_capabilities) || !lock.hook_capabilities.includes(CAPABILITY) ||
      // Prepared installation contexts keep the command hook; never borrow their resident.
      lock.installReceipt || lock.marketplaceId || lock.pluginRoot ||
      !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Unavailable("rendezvous-invalid");
  }
  return { port, token: lock.hook_token, generation: lock.hook_generation };
}

export function exchange({ connect, port, bytes, deadlineAt }) {
  return new Promise((resolvePromise, reject) => {
    const remaining = deadlineAt - Date.now();
    if (remaining <= 0) return reject(new Unavailable("resident-timeout"));
    let socket;
    let settled = false;
    const chunks = [];
    let size = 0;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      socket?.destroy();
      if (error) reject(error);
      else resolvePromise(value);
    };
    const timer = setTimeout(() => finish(new Unavailable("resident-timeout")), remaining);
    try {
      socket = connect({ host: "127.0.0.1", port });
    } catch {
      return finish(new Unavailable("resident-connection-failed"));
    }
    socket.setNoDelay?.(true);
    socket.on("connect", () => socket.write(bytes));
    socket.on("data", chunk => {
      const index = chunk.indexOf(10);
      const part = index >= 0 ? chunk.subarray(0, index) : chunk;
      size += part.length;
      if (size >= MESSAGE_LIMIT) return finish(new Unavailable("resident-reply-oversize"));
      chunks.push(part);
      if (index >= 0) finish(null, Buffer.concat(chunks));
    });
    socket.on("error", () => finish(new Unavailable("resident-connection-failed")));
    socket.on("close", () => finish(new Unavailable("resident-reply-incomplete")));
  });
}

async function residentPost({ input, environment, connect, discoveryHome }) {
  const started = Date.now();
  const { port, token, generation } = endpointOf(readLock(discoveryHome));
  // SDK input carries workingDirectory; the resident's payload contract reads cwd.
  const payload = { ...input, cwd: input.cwd ?? input.workingDirectory };
  // Accounting and target invalidation consume the invocation, never its output.
  delete payload.toolResult;
  delete payload.tool_result;
  payload._agentWorktrees = {
    nativePolicy: 1,
    environment: Object.fromEntries(FORWARDED.map(name => [name, environment[name] ?? null])),
  };
  const request = {
    version: 1, token, kind: "postToolUse", hook_generation: generation, payload,
    deadline: Date.now() / 1000 + Math.max(0, BUDGET_MS - (Date.now() - started)) / 1000,
  };
  const bytes = Buffer.from(JSON.stringify(request) + "\n", "utf8");
  if (bytes.length > MESSAGE_LIMIT) throw new Unavailable("resident-request-oversize");
  const raw = await exchange({ connect, port, bytes, deadlineAt: started + BUDGET_MS });
  let reply;
  try { reply = JSON.parse(decoder.decode(raw)); }
  catch { throw new Unavailable("resident-reply-invalid"); }
  if (object(reply) && reply.version === 1 && reply.fallback === true) {
    throw new Unavailable(REFUSALS.has(reply.reason) ? `resident-refused:${reply.reason}` : "resident-refused");
  }
  if (!object(reply) || reply.version !== 1 ||
      !Array.isArray(reply.capabilities) || !reply.capabilities.includes(CAPABILITY) ||
      !object(reply.result) ||
      ("additionalContext" in reply.result && typeof reply.result.additionalContext !== "string")) {
    throw new Unavailable("resident-reply-invalid");
  }
  if (Date.now() - started > BUDGET_MS) throw new Unavailable("resident-timeout");
  const context = reply.result.additionalContext;
  return context ? { additionalContext: context } : {};
}

// POSIX command hooks run their local advisory when the resident is unavailable.
// Like the bash wrapper (`cd "$HOME" || cd /`), it starts in home with AGENT_HOME
// unchanged, so a relative override names the same advisory root.
// A fallback that overruns is terminated, escalated to SIGKILL, and only
// released once its exit is observed, so repeated calls cannot accumulate children.
function wrapperDirectory(home = homedir()) {
  try { if (statSync(home).isDirectory()) return home; } catch { /* Falls back like the wrapper. */ }
  return "/";
}

export function createLocalPostFallback({ scriptsRoot, environment = process.env }) {
  return (payload, { timeoutMs = CALLBACK_BUDGET_MS, reapMs = REAP_MS } = {}) =>
    new Promise((resolvePromise, reject) => {
      const child = spawn("python3", [join(scriptsRoot, "hook_client.py"), "postToolUse", "--local-fallback"], {
        windowsHide: true, cwd: wrapperDirectory(),
        env: { ...environment, PYTHONDONTWRITEBYTECODE: "1" },
        stdio: ["pipe", "pipe", "ignore"],
      });
      const chunks = [];
      let size = 0;
      let failure = null;
      let exited = false;
      let settled = false;
      const timers = [];
      const finish = (error, value) => {
        if (settled) return;
        settled = true;
        for (const timer of timers) clearTimeout(timer);
        child.stdin?.destroy();
        child.stdout?.destroy();
        if (error) reject(error); else resolvePromise(value);
      };
      const stop = reason => {
        if (failure) return;
        failure = new Error(reason);
        if (exited) return finish(failure);
        try { child.kill("SIGTERM"); } catch { /* The exit handler settles. */ }
        timers.push(setTimeout(() => {
          try { child.kill("SIGKILL"); } catch { /* The exit handler settles. */ }
        }, KILL_GRACE_MS));
        timers.push(setTimeout(() => finish(new Error("local-fallback-unreaped")), Math.max(0, reapMs)));
      };
      timers.push(setTimeout(() => stop("local-fallback-timeout"), Math.max(1, timeoutMs)));
      child.on("error", () => {
        if (child.pid === undefined) return finish(new Error("local-fallback-failed"));
        stop("local-fallback-failed");
      });
      child.on("exit", () => {
        exited = true;
        if (failure) finish(failure);
      });
      child.on("close", (code, signal) => {
        if (failure) return finish(failure);
        if (code !== 0 || signal) return finish(new Error("local-fallback-failed"));
        try {
          const stdout = Buffer.concat(chunks).toString("utf8");
          const result = stdout.trim() ? JSON.parse(stdout) : {};
          if (!object(result) || (result.additionalContext !== undefined &&
              typeof result.additionalContext !== "string")) throw new Error();
          finish(null, result.additionalContext ? { additionalContext: result.additionalContext } : {});
        } catch { finish(new Error("local-fallback-invalid")); }
      });
      child.stdout?.on("data", chunk => {
        size += chunk.length;
        if (size > MESSAGE_LIMIT) return stop("local-fallback-invalid");
        chunks.push(chunk);
      });
      child.stdout?.on("error", () => {});
      child.stdin?.on("error", () => {});
      child.stdin?.end(JSON.stringify(payload), "utf8");
    });
}

function withinDeadline(promise, deadlineAt) {
  let timer;
  const expired = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("local-fallback-timeout")), Math.max(0, deadlineAt - Date.now()));
  });
  return Promise.race([promise, expired]).finally(() => clearTimeout(timer));
}

export function createResidentPostToolHook({
  environment = process.env, connect = netConnect, scriptsRoot,
  localFallback = process.platform === "win32" || !scriptsRoot ?
    null : createLocalPostFallback({ scriptsRoot, environment }),
  report = reason => console.error(`agent-worktrees postToolUse: ${reason}`),
  // Records completed deliveries so the command entry can yield; see
  // resident-handover.mjs.
  handover = null,
}) {
  const reported = new Set();
  const once = reason => {
    if (reported.has(reason)) return;
    reported.add(reason);
    try { report(reason); } catch { /* Diagnostics never affect the tool result. */ }
  };
  return async input => {
    const deadlineAt = Date.now() + CALLBACK_BUDGET_MS;
    if (!object(input) || typeof input.toolName !== "string" ||
        typeof input.workingDirectory !== "string" || !isAbsolute(input.workingDirectory) ||
        typeof input.sessionId !== "string" || !input.sessionId) {
      handover?.withdraw("post");
      once("invalid-sdk-input; advisory/accounting completion is unconfirmed");
      return {};
    }
    if (!RESIDENT_POST_TOOLS.has(input.toolName)) return {};
    try {
      const result = await residentPost({ input, environment, connect, discoveryHome: resolveDiscoveryHome(environment) });
      handover?.confirm("post", input.sessionId);
      return result;
    } catch (error) {
      // A timed-out request may have been delivered; Windows never replays it.
      const reason = error instanceof Unavailable ? error.message : "resident-failed";
      if (localFallback === null) {
        handover?.withdraw("post");
        once(`${UNAVAILABLE} (${reason})`);
        return {};
      }
      const payload = { ...input, cwd: input.cwd ?? input.workingDirectory };
      delete payload.toolResult;
      delete payload.tool_result;
      // Reserve time to reap the fallback child within the same dispatch ceiling.
      const remaining = deadlineAt - CLEANUP_RESERVE_MS - Date.now();
      try {
        if (remaining <= 0) throw new Error("local-fallback-timeout");
        const result = await withinDeadline(localFallback(payload, { timeoutMs: remaining }), deadlineAt);
        handover?.confirm("post", input.sessionId);
        return result;
      } catch (fallbackError) {
        handover?.withdraw("post");
        once(`resident unavailable (${reason}) and local fallback failed (${fallbackError.message}); ` +
          "advisory/accounting completion is unconfirmed");
        return {};
      }
    }
  };
}

export function selectResidentPostToolHooks({
  environment = process.env, createHook,
  report = reason => console.error(`agent-worktrees post-tool selection: ${reason}`),
}) {
  const mode = environment.AGENT_WORKTREES_POST_TOOL_IMPLEMENTATION || "command";
  if (mode === "command") return undefined;
  if (mode !== "resident") {
    report("invalid-implementation; command hook retained");
    return undefined;
  }
  if (environment.COPILOT_EXTENSIONS_CONTEXT) {
    report("prepared installation context; command hook retained");
    return undefined;
  }
  try {
    const hook = createHook();
    if (typeof hook !== "function") throw new Error("resident-hook-unavailable");
    return { onPostToolUse: hook };
  } catch {
    try { report(`resident-hook-unavailable; ${UNAVAILABLE}`); } catch { /* best effort */ }
    return { onPostToolUse: async () => ({}) };
  }
}
