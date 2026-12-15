// Best-effort async PID-backed generation lease for plugins loaded from a local
// promoted-footprint generation (<footprint>/generations/<gen-id>/marketplace/...).
//
// Deferred until after `joinSession()` readiness so load-time I/O never slows
// extension startup. While this extension process OR its parent `copilot` CLI
// process remains alive, `tools/_local_promoted_footprint_fs.py` sees the lease
// record under `<footprint>/generations/.<gen-id>.sessions/` and retains the
// startup generation across rolling promotions.

import { execFile } from "node:child_process";
import { randomBytes } from "node:crypto";
import { unlinkSync } from "node:fs";
import { lstat, mkdir, readFile, readlink, rename, unlink, writeFile } from "node:fs/promises";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const LEASE_SCHEMA = "copilot-extensions.generation-session-lease";
const LEASE_VERSION = 1;
const GENERATIONS_DIR = "generations";
const MARKETPLACE_DIR = "marketplace";
const MANIFEST_NAME = "promoted-footprint.json";
const RECLAIMING_SUFFIX = ".reclaiming";
const IDENTITY_TIMEOUT_MS = 3000;

async function isOrdinaryDir(target) {
  try {
    const info = await lstat(target);
    return info.isDirectory() && !info.isSymbolicLink();
  } catch {
    return false;
  }
}

async function isOrdinaryFile(target) {
  try {
    const info = await lstat(target);
    return info.isFile() && !info.isSymbolicLink();
  } catch {
    return false;
  }
}

async function pathExists(target) {
  try {
    await lstat(target);
    return true;
  } catch {
    return false;
  }
}

function execFileText(file, args, options = {}) {
  return new Promise(resolveResult => {
    try {
      execFile(
        file,
        args,
        {
          windowsHide: true,
          timeout: IDENTITY_TIMEOUT_MS,
          maxBuffer: 16384,
          encoding: "utf8",
          ...options,
        },
        (error, stdout) => {
          if (error || typeof stdout !== "string") {
            resolveResult(null);
            return;
          }
          resolveResult(stdout);
        },
      );
    } catch {
      resolveResult(null);
    }
  });
}

async function readLinuxStartTicks(pid) {
  if (process.platform !== "linux" || !Number.isInteger(pid) || pid <= 0) return null;
  try {
    const raw = await readFile(`/proc/${pid}/stat`, "utf8");
    const rparen = raw.lastIndexOf(")");
    if (rparen < 0) return null;
    const fields = raw.slice(rparen + 2).trim().split(/\s+/);
    if (fields.length <= 19) return null;
    const ticks = Number.parseInt(fields[19], 10);
    return Number.isSafeInteger(ticks) && ticks >= 0 ? ticks : null;
  } catch {
    return null;
  }
}

async function readDarwinStartId(pid) {
  if (process.platform !== "darwin" || !Number.isInteger(pid) || pid <= 0) return null;
  const stdout = await execFileText("ps", ["-p", String(pid), "-o", "lstart="], {
    env: { ...process.env, LC_ALL: "C", TZ: "UTC" },
  });
  const trimmed = stdout?.trim();
  return trimmed || null;
}

async function readWindowsStartTicksMap(pids) {
  const result = new Map();
  if (process.platform !== "win32") return result;
  const valid = pids.filter(p => Number.isInteger(p) && p > 0);
  if (valid.length === 0) return result;
  const systemRoot = process.env.SystemRoot || "C:\\Windows";
  const psExe = join(systemRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
  const script = valid
    .map(p => `try { $t = ([System.Diagnostics.Process]::GetProcessById(${p})).StartTime.ToFileTimeUtc(); Write-Output "${p}:$t" } catch {}`)
    .join("; ");
  const stdout = await execFileText(psExe, [
    "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script,
  ]);
  if (!stdout) return result;
  for (const line of stdout.split(/\r?\n/)) {
    const idx = line.indexOf(":");
    if (idx <= 0) continue;
    const pid = Number.parseInt(line.slice(0, idx).trim(), 10);
    const ticksText = line.slice(idx + 1).trim();
    // Preserve 64-bit Windows FILETIME (> Number.MAX_SAFE_INTEGER) losslessly as a decimal string.
    if (Number.isInteger(pid) && pid > 0 && /^\d+$/.test(ticksText)) {
      result.set(pid, ticksText);
    }
  }
  return result;
}

async function readLinuxPidNamespace() {
  if (process.platform !== "linux") return null;
  try {
    const target = await readlink("/proc/self/ns/pid");
    return typeof target === "string" && target.trim() ? target.trim() : null;
  } catch {
    return null;
  }
}

async function collectCreationIdentities(pid, ppid) {
  const fields = {};
  const validPpid = Number.isInteger(ppid) && ppid > 0 ? ppid : null;
  if (process.platform === "linux") {
    const [selfTicks, parentTicks, pidNs] = await Promise.all([
      readLinuxStartTicks(pid),
      validPpid ? readLinuxStartTicks(validPpid) : Promise.resolve(null),
      readLinuxPidNamespace(),
    ]);
    if (selfTicks !== null) fields.process_start_ticks = selfTicks;
    if (parentTicks !== null) fields.ppid_start_ticks = parentTicks;
    if (pidNs !== null) fields.pid_namespace = pidNs;
  } else if (process.platform === "win32") {
    const map = await readWindowsStartTicksMap(validPpid ? [pid, validPpid] : [pid]);
    if (map.has(pid)) fields.process_start_ticks = map.get(pid);
    if (validPpid && map.has(validPpid)) fields.ppid_start_ticks = map.get(validPpid);
  } else if (process.platform === "darwin") {
    const [selfId, parentId] = await Promise.all([
      readDarwinStartId(pid),
      validPpid ? readDarwinStartId(validPpid) : Promise.resolve(null),
    ]);
    if (selfId !== null) fields.process_start_id = selfId;
    if (parentId !== null) fields.ppid_start_id = parentId;
  }
  return fields;
}

export async function resolvePromotedGeneration(pluginRoot) {
  const raw = typeof pluginRoot === "string" && pluginRoot.trim()
    ? pluginRoot.trim()
    : (process.env.COPILOT_PLUGIN_ROOT?.trim() || fileURLToPath(new URL("../../", import.meta.url)));
  if (!raw || !isAbsolute(raw)) return null;

  let current = resolve(raw);
  for (let depth = 0; depth < 16; depth++) {
    const parent = dirname(current);
    const name = current.slice(parent.length).replace(/^[/\\]+/, "");
    if (name === MARKETPLACE_DIR) {
      const genDir = parent;
      const generationsDir = dirname(genDir);
      const footprintRoot = dirname(generationsDir);
      const generationName = genDir.slice(generationsDir.length).replace(/^[/\\]+/, "");
      const generationsLabel = generationsDir.slice(footprintRoot.length).replace(/^[/\\]+/, "");
      if (
        generationsLabel === GENERATIONS_DIR &&
        generationName &&
        !generationName.startsWith(".") &&
        generationName !== "." &&
        generationName !== ".." &&
        await isOrdinaryDir(footprintRoot) &&
        await isOrdinaryDir(generationsDir) &&
        await isOrdinaryDir(genDir) &&
        await isOrdinaryFile(join(footprintRoot, MANIFEST_NAME))
      ) {
        return { footprintRoot, generationsDir, generationDir: genDir, generationName };
      }
    }
    if (parent === current) break;
    current = parent;
  }
  return null;
}

export async function acquireGenerationLease({ plugin = "agent-worktrees", pluginRoot } = {}) {
  try {
    const resolved = await resolvePromotedGeneration(pluginRoot);
    if (!resolved) return null;
    const reclaimingPath = join(resolved.generationsDir, `.${resolved.generationName}${RECLAIMING_SUFFIX}`);
    if (await pathExists(reclaimingPath)) return null;

    const validPpid = Number.isInteger(process.ppid) && process.ppid > 0 ? process.ppid : null;
    const identityFields = await collectCreationIdentities(process.pid, validPpid);

    if (await pathExists(reclaimingPath)) return null;
    const sessionsDir = join(resolved.generationsDir, `.${resolved.generationName}.sessions`);
    await mkdir(sessionsDir, { recursive: true, mode: 0o700 });
    if (!await isOrdinaryDir(sessionsDir)) return null;

    const safePlugin = String(plugin || "session").replace(/[^A-Za-z0-9_-]/g, "-").slice(0, 48);
    const nonce = randomBytes(4).toString("hex");
    const leasePath = join(sessionsDir, `ext-${safePlugin}-${process.pid}-${nonce}.json`);
    const tempPath = join(sessionsDir, `.${safePlugin}-${process.pid}-${nonce}.tmp`);

    const payload = {
      schema: LEASE_SCHEMA,
      version: LEASE_VERSION,
      generation: resolved.generationName,
      plugin: safePlugin,
      pid: process.pid,
      ...(validPpid !== null ? { ppid: validPpid } : {}),
      ...identityFields,
      created_at: new Date().toISOString(),
    };

    try {
      await writeFile(tempPath, `${JSON.stringify(payload)}\n`, { encoding: "utf8", mode: 0o600, flag: "wx" });
      await rename(tempPath, leasePath);
    } catch {
      try { await unlink(tempPath); } catch {}
      return null;
    }

    // Dekker post-publish revalidation: back off cleanly if reclamation won the race.
    if (await pathExists(reclaimingPath) || !await isOrdinaryDir(resolved.generationDir)) {
      try { await unlink(leasePath); } catch {}
      return null;
    }

    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      try { unlinkSync(leasePath); } catch {}
    };
    // Keep parent-backed leases on disk if this extension exits while the parent Copilot
    // session stays alive; the pruner collects the lease once both owners have exited.
    if (validPpid === null) {
      process.once("exit", release);
    }
    return { path: leasePath, generation: resolved.generationName, release };
  } catch {
    return null;
  }
}
