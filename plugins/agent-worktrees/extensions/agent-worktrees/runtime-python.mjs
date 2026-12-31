// Resolves the owning installation's slot interpreter for the resident pre-tool
// implementation, so a launch-time selection needs no version-scoped path.
// Mirrors scripts/resolve-runtime.{ps1,sh} tiers 1 and 2 (`current-version`, then
// `last-known-good`) and the runtime root of managed-session.{ps1,sh}. File reads
// only: no process, RPC, timer or new selector. An unresolved runtime returns
// undefined and policy construction reports its existing bounded boundary.
import { lstatSync, readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";

const MARKER = /^\{"version": "[^"\\]+", "completed_at": "[^"\\]+", "pid": (0|[1-9][0-9]*)(, "payload_hash": "[^"\\]+")?\}$/;
const VERSION = /^[A-Za-z0-9][A-Za-z0-9._+-]*$/;
const WINDOWS_ROOTED = /^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+[\\/])/;

function linked(path) {
  try { return lstatSync(path).isSymbolicLink(); }
  catch (error) { return error?.code !== "ENOENT"; }
}

function runtimeRoot(environment, platform) {
  const pointer = environment.COPILOT_EXTENSIONS_CONTEXT;
  if (!pointer) {
    const home = (platform === "win32" ? environment.USERPROFILE : environment.HOME) || homedir();
    return home && isAbsolute(home) ? join(home, ".agent-worktrees") : null;
  }
  if (!isAbsolute(pointer) || basename(pointer) !== "install.json" ||
      (platform === "win32" && !WINDOWS_ROOTED.test(pointer))) return null;
  const root = dirname(resolve(pointer));
  if (basename(root) !== "agent-worktrees" || basename(dirname(root)) !== "plugins") return null;
  for (let ancestor = pointer; ancestor !== dirname(ancestor); ancestor = dirname(ancestor)) {
    if (linked(ancestor)) return null;
  }
  try { if (!lstatSync(pointer).isFile()) return null; }
  catch { return null; }
  return root;
}

function selector(path) {
  try { return readFileSync(path, "utf8").replace(/^\uFEFF/, "").trim(); }
  catch { return ""; }
}

function slotPython(root, version, platform) {
  if (!VERSION.test(version) || version.includes("..")) return undefined;
  const slot = join(root, "versions", version);
  try {
    const raw = readFileSync(join(slot, ".install-complete.json"), "utf8").replace(/\r?\n$/, "");
    if (!MARKER.test(raw) || JSON.parse(raw).version !== version) return undefined;
  } catch { return undefined; }
  if (linked(join(slot, ".venv"))) return undefined;
  for (const environment of [join(slot, ".venv"), slot]) {
    for (const sub of [join("Scripts", "python.exe"), join("bin", "python")]) {
      const candidate = join(environment, sub);
      try {
        const info = statSync(candidate);
        if (info.isFile() && (platform === "win32" || (info.mode & 0o111) !== 0)) return candidate;
      } catch { /* Try the next layout. */ }
    }
  }
  return undefined;
}

export function resolveResidentPython({ environment = process.env, platform = process.platform } = {}) {
  const explicit = environment.AGENT_WORKTREES_RESIDENT_PRE_TOOL_PYTHON;
  if (explicit) return explicit;
  try {
    const root = runtimeRoot(environment, platform);
    if (!root) return undefined;
    for (const name of ["current-version", "last-known-good"]) {
      const version = selector(join(root, name));
      const python = version ? slotPython(root, version, platform) : undefined;
      if (python) return python;
    }
  } catch { /* An unresolved runtime keeps the existing policy boundary. */ }
  return undefined;
}
