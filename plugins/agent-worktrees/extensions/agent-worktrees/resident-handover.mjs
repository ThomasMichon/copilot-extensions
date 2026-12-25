// Command-hook handover proof for the resident tool hooks.
//
// With AGENT_WORKTREES_{PRE,POST}_TOOL_IMPLEMENTATION=resident the hooks.json
// command entries yield to this extension. The selection environment alone
// cannot show that the extension actually registered and is serving, so the
// command entries yield only while this session-scoped file names a live
// extension process that has returned a valid result for that event kind.
// Readers (resident-handover.ps1, resident-handover.sh, hook_resident_selection.py) fail
// closed: a missing, stale, malformed or foreign proof means full evaluation.
import { existsSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { execFile } from "node:child_process";
import { homedir } from "node:os";
import { dirname, isAbsolute, join } from "node:path";

export const HANDOVER_FILE = "agent-worktrees-resident.json";
export const HANDOVER_SCHEMA = "agent-worktrees.resident-handover";
const SESSION_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

// Same root as the substatus.json sidecar in extension.mjs.
export function copilotRoot(environment = process.env, home = homedir()) {
  const raw = environment.COPILOT_HOME?.trim();
  return raw && isAbsolute(raw) ? raw : join(home, ".copilot");
}

// Readers compare this with the named process's own start, so a reused pid never
// proves a stale file. An unsupported platform yields "" and writes no proof.
export function startToken({
  platform = process.platform, pid = process.pid,
  readText = path => readFileSync(path, "utf8"), systemRoot = process.env.SystemRoot,
  execute = execFile,
} = {}) {
  try {
    if (platform === "linux") {
      const text = readText(`/proc/${pid}/stat`);
      const field = text.slice(text.lastIndexOf(") ") + 2).split(" ")[19] ?? "";
      return /^[0-9]{1,20}$/.test(field) ? field : "";
    }
    if (platform === "win32" && systemRoot && isAbsolute(systemRoot) &&
        Number.isSafeInteger(pid) && pid > 0) {
      // Node has no native process-birth API. Query once, asynchronously, after
      // a successful callback; command hooks remain active until it completes.
      return new Promise(resolve => {
        execute(join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"), [
          "-NoProfile", "-NonInteractive", "-Command",
          `$ErrorActionPreference='Stop'; $p=[Diagnostics.Process]::GetProcessById(${pid}); ` +
          "try { [Console]::Out.Write($p.StartTime.ToUniversalTime().ToFileTimeUtc().ToString(" +
          "[Globalization.CultureInfo]::InvariantCulture)) } finally { $p.Dispose() }",
        ], {
          windowsHide: true, cwd: homedir(), encoding: "utf8", maxBuffer: 1024, timeout: 1500,
        }, (error, stdout) => {
          const value = typeof stdout === "string" ? stdout.trim() : "";
          resolve(!error && /^[0-9]{1,20}$/.test(value) ? value : "");
        });
      });
    }
  } catch { /* No proof is written without a start token. */ }
  return "";
}

export function createHandover({
  environment = process.env, home = homedir(), pid = process.pid,
  start, resolveStart = () => startToken({ pid }),
  registerExit = handler => process.once("exit", handler),
} = {}) {
  const flags = { pre: false, post: false };
  let session = null;
  let path = null;
  // The file may not reflect the flags (a failed write or withdrawal is retried).
  let dirty = false;
  let withdrawing = false;
  let resolving = null;
  let exitRegistered = false;

  const ownsProof = () => {
    try {
      const value = JSON.parse(readFileSync(path, "utf8"));
      return value?.pid === pid && value?.start === start && value?.sessionId === session;
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
      return false;
    }
  };

  const removeOwnProof = () => {
    if (ownsProof()) unlinkSync(path);
  };

  const sync = () => {
    if (!path || !start) return;
    const tmp = `${path}.${pid}.tmp`;
    try {
      if (withdrawing && !ownsProof()) {
        // A replacement writer owns the file; our cached flags are obsolete.
        flags.pre = flags.post = false;
        dirty = withdrawing = false;
        return;
      }
      if (!flags.pre && !flags.post) {
        removeOwnProof();
      } else {
        // Like substatus.json, a missing session directory means nothing to prove.
        if (!existsSync(dirname(path))) { dirty = true; return; }
        writeFileSync(tmp, JSON.stringify({
          schema: HANDOVER_SCHEMA, version: 1, sessionId: session, pid, start,
          pre: flags.pre, post: flags.post,
        }), "utf8");
        renameSync(tmp, path);
        if (!exitRegistered) {
          exitRegistered = true;
          registerExit(close);
        }
      }
      dirty = withdrawing = false;
    } catch {
      dirty = true;
      try { unlinkSync(tmp); } catch { /* Best effort. */ }
    }
  };

  function close() {
    flags.pre = flags.post = false;
    if (!path) return;
    try { removeOwnProof(); }
    catch { /* A foreign, missing or unreadable proof is left alone. */ }
  }

  return {
    confirm(kind, sessionId) {
      if (!(kind in flags) || typeof sessionId !== "string" || !SESSION_ID.test(sessionId)) return;
      if (sessionId !== session) {
        if (session) {
          flags.pre = flags.post = false;
          withdrawing = true;
          sync();
        }
        session = sessionId;
        path = join(copilotRoot(environment, home), "session-state", sessionId, HANDOVER_FILE);
        dirty = withdrawing = false;
      }
      if (start === undefined) {
        start = "";
        try {
          const value = resolveStart();
          if (value?.then) {
            resolving = Promise.resolve(value).then(token => {
              start = token;
              sync();
            }).catch(() => { /* Keep command hooks on an unknown process birth. */ });
          } else start = value;
        } catch { /* An unavailable identity keeps command hooks for this writer. */ }
      }
      if (!flags[kind] || dirty || !existsSync(path)) {
        flags[kind] = true;
        sync();
      }
      return resolving;
    },
    withdraw(kind) {
      if (!(kind in flags) || (!flags[kind] && !dirty)) return;
      flags[kind] = false;
      withdrawing = true;
      sync();
    },
    close,
  };
}
