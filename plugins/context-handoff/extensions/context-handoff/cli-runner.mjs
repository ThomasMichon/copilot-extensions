// Cross-platform system-CLI invocation, process probes, and git env hygiene.
import { existsSync, readFileSync } from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { execFile, execFileSync } from "node:child_process";
import { promisify } from "node:util";
import { fileURLToPath } from "node:url";
import { homedir } from "node:os";

export const HANDOFF_CLI_PATH = join(
  dirname(fileURLToPath(import.meta.url)),
  "handoff-cli.mjs",
);
const PLUGIN_ROOT = dirname(dirname(dirname(fileURLToPath(import.meta.url))));
const INSTALLATION_ROOT = dirname(PLUGIN_ROOT);
const CANONICAL_REPOSITORY =
  "https://github.com/ThomasMichon/copilot-extensions";
const RUNTIME_PROVISION_TIMEOUT_MS = 180000;
export const execFileAsync = promisify(execFile);

// --- cross-platform system-CLI invocation ---------------------------------
// Resolve sibling payload/runtime ownership before invoking exact isolated
// Python argv. User-controlled handoff text never becomes shell source.

function resolveSystemCliDescriptor(bin) {
  const layouts = {
    "agent-worktrees": {
      relative:
        process.platform === "win32"
          ? join("bin", "payload", "agent-worktrees.ps1")
          : join("bin", "payload", "agent-worktrees"),
      module: "agent_worktrees",
      runtimeRoot: ".agent-worktrees", // marketplace-isolation: allow agent-worktrees-management
      payloadRootEnv: "AGENT_WORKTREES_PAYLOAD_ROOT",
    },
    "agent-dispatch": {
      relative:
        process.platform === "win32"
          ? join("bin", "agent-dispatch.ps1")
          : join("bin", "agent-dispatch"),
      module: "agent_dispatch",
      runtimeRoot: ".agent-dispatch", // marketplace-isolation: allow agent-dispatch-management
      payloadRootEnv: null,
    },
    "agent-bridge": {
      relative:
        process.platform === "win32"
          ? join("bin", "agent-bridge.ps1")
          : join("bin", "agent-bridge"),
      module: "agent_bridge",
      runtimeRoot: ".agent-bridge", // marketplace-isolation: allow agent-bridge-management
      payloadRootEnv: null,
    },
  };
  const layout = layouts[bin];
  if (!layout) return { path: bin, pluginRoot: null };

  const siblingRoot = join(INSTALLATION_ROOT, bin);
  const manifestPath = join(siblingRoot, "plugin.json");
  const commandPath = join(siblingRoot, layout.relative);
  let manifest;
  try {
    manifest = JSON.parse(readFileSync(manifestPath, "utf-8"));
  } catch {
    throw new Error(`${bin} payload is unavailable in this installation`);
  }
  if (
    manifest?.name !== bin
    || manifest?.repository !== CANONICAL_REPOSITORY
    || !existsSync(commandPath)
  ) {
    throw new Error(`${bin} payload provenance or command path is invalid`);
  }
  return {
    path: commandPath,
    pluginRoot: siblingRoot,
    module: layout.module,
    runtimeRoot: layout.runtimeRoot,
    payloadRootEnv: layout.payloadRootEnv,
  };
}

export function resolveSystemCli(bin) {
  return resolveSystemCliDescriptor(bin).path;
}

function windowsPowerShell() {
  return join(
    process.env.SystemRoot || "C:\\Windows",
    "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
  );
}

export function resolveRuntimePython(resolved, env, cwd, timeout, allowProvision = true) {
  const resolve = process.platform === "win32"
    ? () => {
      const script = [
        "$ErrorActionPreference='Stop'",
        `$env:AGENT_RT_ROOT=Join-Path $env:USERPROFILE '${resolved.runtimeRoot}'`,
        ". (Join-Path $env:COPILOT_PLUGIN_ROOT 'scripts\\resolve-runtime.ps1')",
        "if ($AgentRtPy) {[Console]::Out.Write($AgentRtPy)}",
      ].join("; ");
      return execFileSync(
        windowsPowerShell(),
        ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        { cwd, timeout, env, encoding: "utf-8" },
      ).trim();
    }
    : () => execFileSync("sh", ["-c", [
      `AGENT_RT_ROOT="$HOME/${resolved.runtimeRoot}"`,
      "export AGENT_RT_ROOT",
      '. "$COPILOT_PLUGIN_ROOT/scripts/resolve-runtime.sh"',
      'printf %s "${AGENT_RT_PY:-}"',
    ].join("; ")], {
      cwd, timeout, env, encoding: "utf-8",
    }).trim();
  let python = resolve();
  if (!python) {
    if (!allowProvision) {
      // Best-effort/fire-and-forget callers (e.g. the force-tier auto-sync
      // path, which has no agent judgment in the loop and must never risk
      // blocking the event loop for the up-to-RUNTIME_PROVISION_TIMEOUT_MS
      // self-provisioning step below) opt out of provisioning entirely: an
      // unprovisioned runtime is reported as unavailable, not waited on.
      throw new Error("payload runtime is not yet provisioned (provisioning skipped)");
    }
    const provisionBin = process.platform === "win32"
      ? windowsPowerShell()
      : resolved.path;
    const provisionArgs = process.platform === "win32"
      ? [
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", resolved.path,
        "--help",
      ]
      : ["--help"];
    execFileSync(provisionBin, provisionArgs, {
      cwd,
      timeout: Math.max(timeout, RUNTIME_PROVISION_TIMEOUT_MS),
      env,
      encoding: "utf-8",
      stdio: "ignore",
    });
    python = resolve();
  }
  if (!python || !existsSync(python)) {
    throw new Error("payload runtime provisioning did not produce Python");
  }
  return python;
}

export function isolatedPythonArgs(module, args) {
  return ["-I", "-X", "utf8", "-m", module, ...args];
}

export function runtimeEnvironment(baseEnv, pluginRoot) {
  const env = {
    ...baseEnv,
    COPILOT_PLUGIN_ROOT: pluginRoot,
    PYTHONUTF8: "1",
  };
  delete env.PYTHONHOME;
  delete env.PYTHONPATH;
  return env;
}

export function runCli(bin, args, opts = {}) {
  const { cwd, timeout = 15000, allowProvision = true, ...extra } = opts;
  const resolved = resolveSystemCliDescriptor(bin);
  const resolvedBin = resolved.path;
  const env = resolved.pluginRoot
    ? runtimeEnvironment(
      { ...process.env, ...extra.env },
      resolved.pluginRoot,
    )
    : extra.env;
  const childOptions = { ...extra, env };
  if (resolved.pluginRoot) {
    const python = resolveRuntimePython(
      resolved, env, cwd, timeout, allowProvision,
    );
    if (resolved.payloadRootEnv) {
      env[resolved.payloadRootEnv] = resolved.pluginRoot;
    }
    return execFileSync(
      python,
      isolatedPythonArgs(resolved.module, args),
      {
      ...childOptions, cwd, timeout, encoding: "utf-8",
      },
    );
  }
  return execFileSync(resolvedBin, args, {
    ...childOptions, cwd, timeout, encoding: "utf-8",
  });
}

// Mirrors agent-worktrees' own URL-userinfo/auth-header redaction
// (`repos.py`'s `_redact`) -- a fetch/rebase failure's stderr can include
// the remote URL verbatim, and a URL with embedded credentials
// (`https://user:pass@host/...`) or a bearer/basic auth header would
// otherwise leak through this error text into the extension log and CLI
// output.
export function redactGitDiagnostics(text) {
  return text
    .replace(/(https?:\/\/)[^/@\s]+@/gi, "$1<redacted>@")
    .replace(/(Authorization:\s*(?:Basic|Bearer)\s+)\S+/gi, "$1<redacted>");
}

function describeSyncError(error) {
  const message = error instanceof Error ? error.message : String(error);
  return redactGitDiagnostics(message);
}

// Mirrors agent-worktrees' own `repository_identity_env()`
// (plugins/agent-worktrees/src/agent_worktrees/git_ops.py) for the same
// reason: these probes and the delegated sync always supply their checkout
// explicitly via `cwd`, but an inherited GIT_DIR/GIT_WORK_TREE/
// GIT_INDEX_FILE/etc. can silently override that selection and make the
// safety check inspect (or the sync mutate) a different repository than the
// one this function was asked to sync. GIT_TERMINAL_PROMPT=0 additionally
// keeps an unattended sync from ever blocking on a credential prompt.
const REPOSITORY_CONTEXT_ENV = new Set([
  "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES",
  "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS",
  "GIT_DIR", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_GRAFT_FILE",
  "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_INTERNAL_SUPER_PREFIX",
  "GIT_NAMESPACE", "GIT_NO_REPLACE_OBJECTS", "GIT_OBJECT_DIRECTORY",
  "GIT_PREFIX", "GIT_QUARANTINE_PATH", "GIT_REPLACE_REF_BASE",
  "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
]);
export function sanitizedGitEnv(baseEnv = process.env) {
  const env = { ...baseEnv };
  for (const name of Object.keys(env)) {
    const upper = name.toUpperCase();
    if (
      REPOSITORY_CONTEXT_ENV.has(upper)
      || upper.startsWith("GIT_CONFIG_KEY_")
      || upper.startsWith("GIT_CONFIG_VALUE_")
    ) {
      delete env[name];
    }
  }
  env.GIT_TERMINAL_PROMPT = "0";
  return env;
}

// Ephemeral git config overrides via the GIT_CONFIG_* env protocol
// (equivalent to `-c key=value` on every git invocation in this
// environment, including ones a delegated CLI spawns internally):
// - `rebase.autoStash=false`: for the AGENT-WORKTREES-delegated sync path,
//   which (unlike plainGitSync's own rebase, which ALSO passes
//   `--no-autostash` directly as a redundant belt-and-braces measure) has
//   no CLI flag of its own to ask for this.
// - `core.hooksPath=/dev/null`: mirrors agent-worktrees' own established
//   convention (`git_ops.py`'s `no_hooks` option) for trusted, mechanical
//   plumbing -- a repo's client-side guard hooks (`pre-rebase` etc.) must
//   not be able to block or mutate this unattended sync. Git for Windows'
//   POSIX layer resolves this path the same way agent-worktrees already
//   relies on cross-platform.
// Call AFTER sanitizedGitEnv(), which strips any inherited

export function withUnattendedSyncGitConfig(env) {
  return {
    ...env,
    GIT_CONFIG_COUNT: "2",
    GIT_CONFIG_KEY_0: "rebase.autoStash",
    GIT_CONFIG_VALUE_0: "false",
    GIT_CONFIG_KEY_1: "core.hooksPath",
    GIT_CONFIG_VALUE_1: "/dev/null",
  };
}

// `--git-path` resolves the correct per-worktree location for either rebase
// strategy (merge-based `rebase -i` vs. the older apply-based path).
// Returns { inProgress, error } rather than throwing so callers can
// distinguish "definitely mid-rebase" from "couldn't tell, fail closed" with
// one shape. Deliberately cheap/side-effect-free so it is safe to call twice

// continuing to wait on.
export function isProcessAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code !== "ESRCH";
  }
}

// Queries the OS's own record of when `pid` started, normalized to epoch
// milliseconds -- used as a process-identity fingerprint alongside the pid
// itself (a bare pid, once its original holder exits, can be reused by a
// completely unrelated live process; comparing start times distinguishes
// that from "still the same process"). Both the write side (this
// invocation queries its OWN pid at acquire time) and the read side (a
// later invocation queries the RECORDED holder's pid) go through this SAME
// function, so both sides use identical measurement precision -- comparing
// Node's own `process.uptime()`-derived estimate against the OS's official
// answer for someone else's pid would not reliably match even for the
// exact same process. Returns null if it cannot be determined (unsupported
// platform tool, permissions, the pid no longer exists).
export async function processStartTimeMs(pid) {
  try {
    if (process.platform === "win32") {
      const { stdout } = await execFileAsync(
        windowsPowerShell(),
        [
          "-NoProfile", "-Command",
          `(Get-Process -Id ${pid} -ErrorAction Stop).StartTime.ToFileTimeUtc()`,
        ],
        { timeout: 5000, encoding: "utf-8" },
      );
      const fileTimeTicks = Number(stdout.trim());
      if (!Number.isFinite(fileTimeTicks)) return null;
      // FILETIME: 100ns intervals since 1601-01-01; 11644473600000 is the
      // epoch offset in ms between that and the Unix epoch.
      return Math.round(fileTimeTicks / 10000 - 11644473600000);
    }
    const { stdout } = await execFileAsync(
      "ps", ["-o", "lstart=", "-p", String(pid)],
      { timeout: 5000, encoding: "utf-8" },
    );
    const parsed = Date.parse(stdout.trim());
    return Number.isFinite(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

// Writes this process's own identity token into an already-open,
// freshly-exclusively-created lock fd: a synchronous placeholder FIRST (so
// the file exists and is non-empty the INSTANT the exclusive create
// succeeds, before any async work), then the full identity token (which
// needs an async OS query -- processStartTimeMs, itself a subprocess spawn
// on both platforms) via an in-place truncate+rewrite. Round-31 finding:
// computing the full token BEFORE the exclusive create meant the lock file
// did not exist at all for that query's entire duration -- an outside
// observer (waitForWorktreeSyncToSettle) reading "absent" during that
// window is indistinguishable from "no sync ever started".
//
// Round-32 finding: the placeholder must still be PARSEABLE as
// `pid-startTime-` -- an unparseable placeholder (e.g. bare
// `${pid}-pending`) falls into acquireLock's own age-only reclaim
// fallback, so a process merely SUSPENDED here (not dead) for longer than
// STALE_LOCK_MS could have its own in-progress lock reclaimed out from
// under it, then still finish writing its "final" token on resume,
// running concurrently with the replacement holder. Using
// `${pid}-unknown-pending` instead is parseable (pid, but a deliberately
// unknown start time) -- acquireLock's contention logic treats a live pid
// with no recorded start time as having no basis for identity comparison
// and fails closed (never reclaims), exactly the protection a
// genuinely-alive-but-slow placeholder holder needs; a truly DEAD holder
// (this process crashed before finishing) is still reclaimed immediately
export async function resolveRuntimePythonAsyncNoProvision(
  resolved,
  env,
  cwd,
  timeout,
  { signal } = {},
) {
  if (signal?.aborted) throw new Error("aborted");
  if (timeout <= 0) throw new Error("timeout");
  let python;
  if (process.platform === "win32") {
    const script = [
      "$ErrorActionPreference='Stop'",
      `$env:AGENT_RT_ROOT=Join-Path $env:USERPROFILE '${resolved.runtimeRoot}'`,
      ". (Join-Path $env:COPILOT_PLUGIN_ROOT 'scripts\\resolve-runtime.ps1')",
      "if ($AgentRtPy) {[Console]::Out.Write($AgentRtPy)}",
    ].join("; ");
    const { stdout } = await execFileAsync(
      windowsPowerShell(),
      ["-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
      { cwd, timeout, env, signal, encoding: "utf-8", windowsHide: true },
    );
    python = stdout.trim();
  } else {
    const { stdout } = await execFileAsync("sh", ["-c", [
      `AGENT_RT_ROOT="$HOME/${resolved.runtimeRoot}"`,
      "export AGENT_RT_ROOT",
      '. "$COPILOT_PLUGIN_ROOT/scripts/resolve-runtime.sh"',
      'printf %s "${AGENT_RT_PY:-}"',
    ].join("; ")], { cwd, timeout, env, signal, encoding: "utf-8", windowsHide: true });
    python = stdout.trim();
  }
  if (!python || !existsSync(python)) {
    throw new Error("payload runtime is not yet provisioned (provisioning skipped)");
  }
  return python;
}

// Non-blocking, non-provisioning CLI helper for ephemeral fire-and-forget hints
// (such as turn-1 seed-arrival observation). Never runs the blocking installer.
// Shares one deadline and cancellation signal across runtime resolution and CLI
// execution so total elapsed time stays bounded within `timeout`.
export async function runCliAsync(bin, args, opts = {}) {
  const { cwd, timeout = 2000, allowProvision = false, signal, env: extraEnv } = opts;
  if (signal?.aborted) return { ok: false, stdout: "", reason: "aborted" };
  const deadline = Date.now() + Math.max(0, timeout);
  const remaining = () => Math.max(0, deadline - Date.now());
  if (remaining() <= 0) return { ok: false, stdout: "", reason: "timeout" };

  let resolved;
  try {
    resolved = resolveSystemCliDescriptor(bin);
  } catch (error) {
    return { ok: false, stdout: "", reason: describeCliError(error) };
  }
  const env = resolved.pluginRoot
    ? runtimeEnvironment({ ...process.env, ...extraEnv }, resolved.pluginRoot)
    : extraEnv;
  try {
    let command = resolved.path;
    let argv = args;
    if (resolved.pluginRoot) {
      const resolveBudget = remaining();
      if (signal?.aborted) return { ok: false, stdout: "", reason: "aborted" };
      if (resolveBudget <= 0) return { ok: false, stdout: "", reason: "timeout" };
      if (allowProvision) {
        command = resolveRuntimePython(resolved, env, cwd, resolveBudget, true);
      } else {
        command = await resolveRuntimePythonAsyncNoProvision(
          resolved,
          env,
          cwd,
          resolveBudget,
          { signal },
        );
      }
      if (resolved.payloadRootEnv) env[resolved.payloadRootEnv] = resolved.pluginRoot;
      argv = isolatedPythonArgs(resolved.module, args);
    }
    const execBudget = remaining();
    if (signal?.aborted) return { ok: false, stdout: "", reason: "aborted" };
    if (execBudget <= 0) return { ok: false, stdout: "", reason: "timeout" };
    const { stdout } = await execFileAsync(command, argv, {
      cwd, timeout: execBudget, env, signal, encoding: "utf-8", windowsHide: true,
    });
    return { ok: true, stdout: String(stdout || "") };
  } catch (error) {
    return { ok: false, stdout: "", reason: describeCliError(error) };
  }
}

export function describeCliError(error) {
  return (
    error?.stderr
    || error?.stdout
    || error?.message
    || String(error)
  ).toString().trim();
}

export function cliJson(bin, argv, cwd, timeout = 15000, execute = runCli) {
  try {
    return JSON.parse(execute(bin, argv, { cwd, timeout }));
  } catch (error) {
    const stdout = error?.stdout?.toString().trim();
    if (stdout) {
      try {
        return JSON.parse(stdout);
      } catch {
        // Preserve the original command failure when stdout is not JSON.
      }
    }
    throw error;
  }
}


export function copilotHome() {
  const override = process.env.COPILOT_HOME?.trim();
  if (override && isAbsolute(override)) return override;
  return join(homedir(), ".copilot");
}


export { resolveSystemCliDescriptor, describeSyncError };
