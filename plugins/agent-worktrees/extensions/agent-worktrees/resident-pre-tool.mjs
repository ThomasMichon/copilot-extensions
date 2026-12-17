import { createHash } from "node:crypto";
import { execFile } from "node:child_process";
import { lstatSync, readFileSync, statSync } from "node:fs";
import { connect as netConnect } from "node:net";
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";
import { createManagedSessionAdmission } from "./managed-session.mjs";
import {
  BUDGET_MS, CAPABILITY, FORWARDED, REFUSALS, RESIDENT_POST_TOOLS, Unavailable,
  endpointOf, exchange, readLock, resolveDiscoveryHome,
} from "./resident-post-tool.mjs";

const GUARDS = [
  "statelessness_guard.py", "cross_repo_guard.py",
  "anchor_write_guard.py", "pr_supersede_guard.py",
];
// Same tool set as the hooks.json preToolUse matcher. Every guard is a fast allow
// for any other tool, so the command hook never runs for them either.
export const RESIDENT_PRE_TOOLS = RESIDENT_POST_TOOLS;
// Mirrors pr_supersede_guard.SHELL_TOOLS.
const SHELL_TOOLS = new Set([
  "bash", "sh", "shell", "powershell", "pwsh", "cmd", "run", "run_command",
  "execute", "exec", "terminal",
]);
const REQUEST_LIMIT = 2 * 1024 * 1024;
const BOUNDARY = "[agent-worktrees pre-tool] Boundary:";
// native_tool_policy._bounded_result may cut a later boundary from a long result.
const TRUNCATED = "[agent-worktrees pre-tool] Text truncated to fit native response.";
// Mirrors native_tool_policy.POLICY_SOURCES; the resident refuses a different revision.
const POLICY_SOURCES = [
  "anchor_registry.py", "anchor_shell_parser.py", "anchor_write_guard.py",
  "cross_repo_guard.py", "guarded_anchor_map.py", "hook_client.py",
  "hook_pre_policy.py", "hook_runtime.py", "posix_heredoc_parser.py", "pr_supersede_guard.py",
  "registry_root.py", "statelessness_guard.py", "tool_call_forms.py",
];
const REVISION_CAPABILITY = "native-tool-policy-revision-v1";
const ELEVATION_PROBE_MS = 3000;
const ELEVATION_ATTEMPTS = 3;
const decoder = new TextDecoder("utf-8", { fatal: true });
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);

function boundedFile(path, limit) {
  for (let attempt = 0; attempt < 2; attempt++) {
    const before = lstatSync(path, { bigint: true });
    if (!before.isFile() || before.isSymbolicLink() || before.size > BigInt(limit)) {
      throw new Error("unsafe-policy-file");
    }
    const bytes = readFileSync(path);
    const after = lstatSync(path, { bigint: true });
    if (bytes.length <= limit && stamp(before) === stamp(after)) {
      return decoder.decode(bytes);
    }
  }
  throw new Error("policy-file-changed");
}

function stamp(info) {
  return [info.dev, info.ino, info.size, info.mtimeNs, info.ctimeNs].join(":");
}

function sourceStamps(scriptsRoot, names) {
  return names.map(name => {
    const info = lstatSync(join(scriptsRoot, name), { bigint: true });
    if (!info.isFile() || info.isSymbolicLink()) throw new Error("unsafe-policy-file");
    return stamp(info);
  }).join("|");
}

function policyGeneration(scriptsRoot) {
  return sourceStamps(scriptsRoot, ["hook-read-policy.json", ...GUARDS]);
}

function policyRevision(scriptsRoot) {
  const digest = createHash("sha256");
  for (const name of POLICY_SOURCES) {
    const source = boundedFile(join(scriptsRoot, name), 131072).replaceAll("\r\n", "\n");
    digest.update(`${name}\0${createHash("sha256").update(source, "utf8").digest("hex")}\n`, "utf8");
  }
  return digest.digest("hex");
}

function matchesReadPolicy(scriptsRoot) {
  const policy = JSON.parse(boundedFile(join(scriptsRoot, "hook-read-policy.json"), 4096));
  if (!object(policy) || policy.schema !== "agent-worktrees.native-read-policy" ||
      policy.version !== 1 || !object(policy.guards) ||
      Object.keys(policy.guards).length !== GUARDS.length) return false;
  return GUARDS.every(name => {
    const expected = policy.guards[name];
    if (typeof expected !== "string" || !/^[0-9a-f]{64}$/.test(expected)) return false;
    const source = boundedFile(join(scriptsRoot, name), 131072).replaceAll("\r\n", "\n");
    return createHash("sha256").update(source, "utf8").digest("hex") === expected;
  });
}

function hotStop(environment) {
  if (environment.COPILOT_EXTENSIONS_CONTEXT?.trim()) return null;
  const override = environment.PRETOOL_KILLSWITCH_STATE_FILE;
  if (override && (process.platform === "win32" ?
      !/^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))/.test(override) :
      !isAbsolute(override))) return null;
  const durable = environment.COPILOT_EXTENSIONS_DURABLE_HOME?.trim();
  if (!override && durable && (process.platform === "win32" ?
      !/^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))/.test(durable) :
      !isAbsolute(durable))) return null;
  const path = override || (durable
    ? join(durable, "killSwitches", "pretool-killswitch.json")
    : join(homedir(), ".copilot-extensions", "killSwitches", "pretool-killswitch.json"));
  try {
    const value = JSON.parse(boundedFile(path, 16384));
    if (!object(value) || typeof value.active !== "boolean") return null;
    if ("contract" in value && (!object(value.contract) ||
        value.contract.id !== "copilot-extensions.pretool-killswitch" ||
        value.contract.version !== 1)) return null;
    return value.active;
  } catch (error) {
    return error.code === "ENOENT" ? false : null;
  }
}

function validResult(value) {
  return object(value) &&
    Object.keys(value).every(name =>
      ["permissionDecision", "permissionDecisionReason", "additionalContext"].includes(name)) &&
    (value.permissionDecision === undefined || ["allow", "ask", "deny"].includes(value.permissionDecision)) &&
    (value.permissionDecisionReason === undefined || typeof value.permissionDecisionReason === "string") &&
    (value.additionalContext === undefined || typeof value.additionalContext === "string");
}

function incompleteResult(result) {
  return [result.additionalContext, result.permissionDecisionReason].some(text =>
    text?.includes(BOUNDARY) || text?.includes(TRUNCATED));
}

function unavailable(boundary) {
  return { additionalContext: `[agent-worktrees pre-tool] Boundary: ${boundary}. Effect: this component could not evaluate policy; missing evidence is not authorization. This hook did not execute the tool; independent policy decisions remain in force. Next: inspect the selected installation pre-tool files and existing repairing-worktrees guidance; use its catalog command read-only doctor only if available. Retry: do not repeat the tool solely for this warning; inspect its result first, and retry evaluation only after this boundary changes.` };
}

export function createPythonPolicy({ scriptsRoot, python, environment = process.env }) {
  if (!isAbsolute(python) || !statSync(python).isFile()) {
    throw new Error("resident pre-tool policy requires an absolute existing interpreter");
  }
  const invoke = payload => new Promise((resolve, reject) => {
    const frame = JSON.stringify(payload) + "\n";
    for (const name of [...GUARDS, "hook_client.py", "hook_runtime.py", "pretool_killswitch.py",
      "hook_pre_relevance.py", "hook_pre_policy.py", "hook_policy_process.py"]) {
      try { boundedFile(join(scriptsRoot, name), 131072); }
      catch (error) {
        if (!GUARDS.includes(name) || error?.code !== "ENOENT") throw error;
      }
    }
    let timer;
    let timedOut = false;
    let inputFailed = false;
    const child = execFile(python, ["-X", "utf8", "-B", join(scriptsRoot, "hook_policy_process.py")], {
      windowsHide: true, cwd: homedir(), env: { ...environment, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
      encoding: "utf8", maxBuffer: 65536,
    }, (error, stdout, stderr) => {
      clearTimeout(timer);
      child.stdin?.destroy();
      if (timedOut || error?.code === 4) return reject(new Error("policy-process-timeout"));
      if (error?.code === 3) return reject(new Error("policy-lifetime-unavailable"));
      if (error || inputFailed) return reject(new Error("policy-process-failed"));
      if (!stdout.trim() && hotStop(environment) !== true) {
        return reject(new Error("policy-response-empty"));
      }
      try {
        const result = stdout.trim() ? JSON.parse(stdout) : {};
        if (!validResult(result)) throw new Error("invalid-policy-response");
        if (stderr) process.stderr.write(stderr);
        resolve(result);
      }
      catch { reject(new Error("policy-response-invalid")); }
    });
    timer = setTimeout(() => {
      timedOut = true;
      // EOF reaches the actual worker behind a venv launcher, not just its shim.
      child.stdin?.destroy();
      child.kill();
    }, 28000);
    timer.unref();
    child.stdin?.on("error", () => {
      inputFailed = true;
      child.stdin.destroy();
      child.kill();
    });
    child.stdin?.write(frame, "utf8");
  });
  invoke.python = python;
  return invoke;
}

// Matches cross_repo_guard._is_elevated. Token elevation cannot change for a
// running process, so one answer is cached; an unknown answer is never guessed.
export function createElevationProbe({ python, platform = process.platform }) {
  let known = null;
  let pending = null;
  let attempts = 0;
  return () => {
    if (known !== null) return Promise.resolve(known);
    if (pending) return pending;
    if (platform !== "win32" || attempts >= ELEVATION_ATTEMPTS) return Promise.resolve(null);
    const selected = typeof python === "function" ? python() : python;
    if (typeof selected !== "string" || !isAbsolute(selected)) return Promise.resolve(null);
    attempts++;
    pending = new Promise(resolvePromise => {
      const settle = value => {
        if (value !== null) known = value;
        pending = null;
        resolvePromise(value);
      };
      try {
        execFile(selected, [
          "-I", "-S", "-B", "-c",
          "import ctypes;print(int(bool(ctypes.windll.shell32.IsUserAnAdmin())))",
        ], {
          windowsHide: true, cwd: homedir(), timeout: ELEVATION_PROBE_MS,
          encoding: "utf8", maxBuffer: 1024,
        }, (error, stdout) => {
          const answer = error ? "" : String(stdout).trim();
          settle(answer === "1" ? true : answer === "0" ? false : null);
        });
      } catch {
        settle(null);
      }
    });
    return pending;
  };
}

// Inputs whose evaluation needs the caller's own context stay on the Python policy:
// native write forms an older resident cannot classify, installation contexts, and
// shell commands that may need caller-scoped PR observations (a superset of
// pr_supersede_guard.needs_observations, which a native frame cannot satisfy).
function requiresCallerPolicy(input, environment) {
  if ("toolCalls" in input || ["apply_patch", "multi_edit"].includes(input.toolName)) return true;
  if (environment.COPILOT_EXTENSIONS_CONTEXT?.trim()) return true;
  if (!SHELL_TOOLS.has(input.toolName)) return false;
  const args = JSON.stringify("toolArgs" in input ? input.toolArgs : input.tool_input) ?? "";
  return args.toLowerCase().includes("close") || args.includes("\\u");
}

// The same selected-resident request the Windows command hook sends. Any doubt
// throws, and the caller re-evaluates with the Python policy instead.
async function residentPre({ input, environment, connect, endpoint, callerElevated, policyRevision }) {
  const started = Date.now();
  const payload = { ...input, cwd: input.workingDirectory };
  payload._agentWorktrees = {
    nativePolicy: 1,
    environment: Object.fromEntries(FORWARDED.map(name => [name, environment[name] ?? null])),
    callerElevated,
    policyRevision,
  };
  const request = {
    version: 1, token: endpoint.token, kind: "preToolUse", hook_generation: endpoint.generation, payload,
    deadline: Date.now() / 1000 + Math.max(0, BUDGET_MS - (Date.now() - started)) / 1000,
  };
  const bytes = Buffer.from(JSON.stringify(request) + "\n", "utf8");
  if (bytes.length > REQUEST_LIMIT) throw new Unavailable("resident-request-oversize");
  const raw = await exchange({ connect, port: endpoint.port, bytes, deadlineAt: started + BUDGET_MS });
  let reply;
  try { reply = JSON.parse(decoder.decode(raw)); }
  catch { throw new Unavailable("resident-reply-invalid"); }
  if (object(reply) && reply.version === 1 && reply.fallback === true) {
    throw new Unavailable(REFUSALS.has(reply.reason) ? `resident-refused:${reply.reason}` : "resident-refused");
  }
  if (!object(reply) || reply.version !== 1 ||
      !Array.isArray(reply.capabilities) || !reply.capabilities.includes(CAPABILITY) ||
      !reply.capabilities.includes(REVISION_CAPABILITY) || !validResult(reply.result)) {
    throw new Unavailable("resident-reply-invalid");
  }
  if (Date.now() - started > BUDGET_MS) throw new Unavailable("resident-timeout");
  const result = reply.result;
  // A boundary means the resident could not evaluate some guard (for example its
  // deadline), and truncation may have removed one; the pure guards are re-run
  // locally rather than accepted partially.
  if (result.permissionDecision !== "deny" && incompleteResult(result)) {
    throw new Unavailable("resident-boundary");
  }
  return result;
}

export function createResidentPreToolHook({
  scriptsRoot, invokePolicy, environment = process.env,
  python = environment.AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON || invokePolicy?.python,
  admit = createManagedSessionAdmission({ scriptsRoot, environment, python }),
  report = reason => console.error(`agent-worktrees resident preToolUse: ${reason}`),
  platform = process.platform,
  connect = netConnect,
  discoveryHome = resolveDiscoveryHome(environment, platform),
  probeElevation = createElevationProbe({ python, platform }),
  // Records that this hook returned a valid evaluated result, so the command
  // entry can yield; see resident-handover.mjs.
  handover = null,
}) {
  let generation = null;
  let readPolicyMatches = false;
  let revision = { stamps: null, value: null };
  const reported = new Set();
  // The resident evaluates the guards it loaded; it must prove they are this
  // caller's sources, or a payload-only update would be judged by older guards.
  const currentRevision = () => {
    const stamps = sourceStamps(scriptsRoot, POLICY_SOURCES);
    if (stamps !== revision.stamps) {
      const value = policyRevision(scriptsRoot);
      if (stamps !== sourceStamps(scriptsRoot, POLICY_SOURCES)) throw new Unavailable("policy-sources-changing");
      revision = { stamps, value };
    }
    return revision.value;
  };
  // Windows evaluates guards in the selected resident, like the command hook,
  // without starting an interpreter per call. POSIX keeps the Python policy.
  const nativePolicy = async input => {
    const lock = readLock(discoveryHome);
    const endpoint = endpointOf(lock);
    if (!Array.isArray(lock.hook_capabilities) || !lock.hook_capabilities.includes(REVISION_CAPABILITY)) {
      throw new Unavailable("resident-policy-revision-unsupported");
    }
    const policyRevision = currentRevision();
    const callerElevated = await probeElevation();
    if (typeof callerElevated !== "boolean") throw new Unavailable("caller-elevation-unknown");
    return residentPre({ input, environment, connect, endpoint, callerElevated, policyRevision });
  };
  return async input => {
    try {
      if (!object(input) || typeof input.toolName !== "string" ||
          typeof input.workingDirectory !== "string" || !isAbsolute(input.workingDirectory) ||
          typeof input.sessionId !== "string" || !input.sessionId) {
        throw new Error("invalid-sdk-input");
      }
      if (!await admit(input)) {
        handover?.withdraw("pre");
        return {};
      }
      const stop = hotStop(environment);
      if (stop === true) {
        handover?.withdraw("pre");
        return {};
      }
      // Every guard returns early for a tool outside the hooks.json matcher, so the
      // read exemption is bound only to the attested guard sources, as before.
      if (stop === false && input.toolName && !("toolCalls" in input) && !("tool_name" in input) &&
          !RESIDENT_PRE_TOOLS.has(input.toolName)) {
        try {
          for (let attempt = 0; attempt < 2; attempt++) {
            const current = policyGeneration(scriptsRoot);
            if (current === generation) break;
            readPolicyMatches = matchesReadPolicy(scriptsRoot);
            // Never cache a result from a concurrently replaced guard generation.
            generation = current === policyGeneration(scriptsRoot) ? current : null;
            if (generation !== null) break;
          }
          if (generation !== null && readPolicyMatches) return {};
        } catch {
          generation = null;
          readPolicyMatches = false;
        }
      }
      let result;
      if (platform === "win32" && stop === false && RESIDENT_PRE_TOOLS.has(input.toolName) &&
          !requiresCallerPolicy(input, environment)) {
        try {
          result = await nativePolicy(input);
        } catch { /* The Python policy below is the complete local evaluation. */ }
      }
      // SDK uses workingDirectory; the existing command guard contract uses cwd.
      if (result === undefined) result = await invokePolicy({ ...input, cwd: input.workingDirectory });
      if (!validResult(result)) throw new Error("policy-response-invalid");
      if (incompleteResult(result)) handover?.withdraw("pre");
      else handover?.confirm("pre", input.sessionId);
      return result;
    } catch (error) {
      handover?.withdraw("pre");
      const diagnostic = error?.message;
      let reason = ["invalid-sdk-input", "policy-process-failed", "policy-process-timeout", "policy-lifetime-unavailable", "policy-response-empty",
        "policy-response-invalid", "unsafe-policy-file", "policy-file-changed"].includes(diagnostic) ?
        diagnostic : "policy-unavailable";
      if (!reported.has(reason)) {
        reported.add(reason);
        try { report(reason); }
        catch { reason += "-diagnostic-failed"; }
      }
      return unavailable(reason);
    }
  };
}

export function selectResidentPreToolHooks({
  environment = process.env, createHook,
  report = reason => console.error(`agent-worktrees pre-tool selection: ${reason}`),
}) {
  const mode = environment.AGENT_WORKTREES_PRE_TOOL_IMPLEMENTATION || "command";
  if (mode === "command") return undefined;
  if (mode !== "resident") {
    report("invalid-implementation; command hook retained");
    return undefined;
  }
  try {
    const hook = createHook();
    if (typeof hook !== "function") throw new Error("resident-hook-unavailable");
    return { onPreToolUse: hook };
  } catch {
    let reason = "policy activation unavailable";
    try { report("resident-policy-unavailable; repair interpreter or select command mode"); }
    catch { reason += "-diagnostic-failed"; }
    return {
      onPreToolUse: async () => unavailable(reason),
    };
  }
}
