import {
  existsSync,
  lstatSync,
  readFileSync,
} from "node:fs";
import { access, lstat, readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";

import { DEFAULT_THRESHOLDS, validateThresholds } from "./thresholds.mjs";
import { DEFAULT_HANDOFF_MODE, validateHandoffMode } from "./mode.mjs";
import { DEFAULT_NATIVE_PRESSURE, validateNativePressure } from "./native-pressure.mjs";
import {
  DEFAULT_EVENT_LOG_THRESHOLDS,
  validateEventLogThresholds,
} from "./event-log-pressure.mjs";

export const CONFIG_RELATIVE_PATH = join(".context-handoff", "config.yaml");
// Payload-only plugins in this repo commonly keep user-global configuration in
// a plugin-named hidden home directory. Mirroring the repo-local
// `.context-handoff/config.yaml` shape in `~/.context-handoff/config.yaml`
// keeps the two layers obvious and portable without inventing an install root.
export const USER_CONFIG_RELATIVE_PATH = join(".context-handoff", "config.yaml");

export function describeError(error) {
  return error instanceof Error ? error.message : String(error);
}

export function findRepositoryRoot(startDir) {
  let current = resolve(startDir);
  while (true) {
    if (existsSync(join(current, ".git"))) {
      return current;
    }
    const parent = dirname(current);
    if (parent === current) {
      return null;
    }
    current = parent;
  }
}

async function existsAsync(path) {
  try {
    await access(path);
    return true;
  } catch {
    return false;
  }
}

// Async twin of findRepositoryRoot, using non-blocking fs/promises calls.
// Extension load-time initialization (extension.mjs, pre-joinSession()) uses
// this variant exclusively -- the same class of bug documented for
// agent-bridge's synchronous execSync chain blocking readiness, just a much
// cheaper instance (bounded existsSync-style stats up the tree, no subprocess
// spawns). The synchronous findRepositoryRoot above stays as-is for the CLI
// (handoff-cli.mjs) and tests, where blocking a short-lived process is fine.
export async function findRepositoryRootAsync(startDir) {
  let current = resolve(startDir);
  while (true) {
    if (await existsAsync(join(current, ".git"))) {
      return current;
    }
    const parent = dirname(current);
    if (parent === current) {
      return null;
    }
    current = parent;
  }
}

const THRESHOLD_KEY_MAP = Object.freeze({
  soft_percent: "softPercent",
  hard_percent: "hardPercent",
  force_percent: "forcePercent",
  soft_tokens: "softTokens",
  hard_tokens: "hardTokens",
  force_tokens: "forceTokens",
});
const THRESHOLD_TIERS = Object.freeze(["soft", "hard", "force"]);
const EVENT_LOG_KEY_MAP = Object.freeze({
  advisory_mb: "advisoryMb",
  rollover_mb: "rolloverMb",
});

export function parseContextHandoffConfig(text, source = CONFIG_RELATIVE_PATH) {
  const configuredThresholds = {};
  let configuredMode;
  let configuredNativePressure;
  const configuredEventLog = {};
  let inThresholds = false;
  let sawThresholds = false;
  let inEventLog = false;
  let sawEventLog = false;
  let sawSetting = false;

  for (const [index, rawLine] of text.split(/\r?\n/).entries()) {
    const lineNumber = index + 1;
    if (/^\s*(?:#.*)?$/.test(rawLine)) {
      continue;
    }
    if (!rawLine.startsWith(" ")) {
      inThresholds = false;
      inEventLog = false;
    }
    const modeMatch = rawLine.match(/^mode:\s*(\S+)\s*(?:#.*)?$/);
    if (modeMatch) {
      if (configuredMode != null) {
        throw new Error(`${source}:${lineNumber}: duplicate mode`);
      }
      configuredMode = validateHandoffMode(modeMatch[1], `${source}:${lineNumber}`);
      sawSetting = true;
      continue;
    }
    const nativePressureMatch = rawLine.match(/^native_pressure:\s*(\S+)\s*(?:#.*)?$/);
    if (nativePressureMatch) {
      if (configuredNativePressure != null) {
        throw new Error(`${source}:${lineNumber}: duplicate native_pressure`);
      }
      configuredNativePressure = validateNativePressure(
        nativePressureMatch[1], `${source}:${lineNumber}`,
      );
      sawSetting = true;
      continue;
    }
    if (/^thresholds:\s*(?:#.*)?$/.test(rawLine)) {
      if (sawThresholds) {
        throw new Error(`${source}:${lineNumber}: duplicate thresholds block`);
      }
      sawThresholds = true;
      inThresholds = true;
      sawSetting = true;
      continue;
    }
    if (/^event_log:\s*(?:#.*)?$/.test(rawLine)) {
      if (sawEventLog) {
        throw new Error(`${source}:${lineNumber}: duplicate event_log block`);
      }
      sawEventLog = true;
      inEventLog = true;
      sawSetting = true;
      continue;
    }
    const eventLogMatch = rawLine.match(/^  +(advisory_mb|rollover_mb):\s*(\d+)\s*(?:#.*)?$/);
    if (inEventLog) {
      if (!eventLogMatch) {
        throw new Error(
          `${source}:${lineNumber}: expected event_log block entries (advisory_mb|rollover_mb) ` +
          "as whole megabytes",
        );
      }
      const key = EVENT_LOG_KEY_MAP[eventLogMatch[1]];
      if (Object.hasOwn(configuredEventLog, key)) {
        throw new Error(`${source}:${lineNumber}: duplicate ${eventLogMatch[1]}`);
      }
      configuredEventLog[key] = Number(eventLogMatch[2]);
      continue;
    }

    const match = rawLine.match(
      /^  +(soft_percent|hard_percent|force_percent|soft_tokens|hard_tokens|force_tokens):\s*(\d+(?:\.\d+)?)\s*(?:#.*)?$/,
    );
    if (!inThresholds || !match) {
      throw new Error(
        `${source}:${lineNumber}: expected top-level mode, native_pressure, thresholds, or event_log block entries ` +
        "(soft_percent|hard_percent|force_percent|soft_tokens|hard_tokens|force_tokens)",
      );
    }

    const key = THRESHOLD_KEY_MAP[match[1]];
    if (Object.hasOwn(configuredThresholds, key)) {
      throw new Error(`${source}:${lineNumber}: duplicate ${match[1]}`);
    }
    configuredThresholds[key] = Number(match[2]);
  }

  if (!sawSetting) {
    throw new Error(`${source}: missing mode, native_pressure, thresholds, or event_log block`);
  }

  const result = {};
  if (configuredMode != null) {
    result.mode = configuredMode;
  }
  if (configuredNativePressure != null) {
    result.nativePressure = configuredNativePressure;
  }
  if (Object.keys(configuredThresholds).length) {
    result.thresholds = configuredThresholds;
  }
  if (Object.keys(configuredEventLog).length) {
    result.eventLog = configuredEventLog;
  }
  return Object.freeze(result);
}

export function parseThresholdConfig(text, source = CONFIG_RELATIVE_PATH) {
  const parsed = parseContextHandoffConfig(text, source);
  if (!parsed.thresholds) {
    throw new Error(`${source}: missing thresholds block`);
  }
  return validateThresholds(
    mergeThresholdConfigs(parsed.thresholds),
    source,
  );
}

export function mergeThresholdConfigs(...layers) {
  const merged = { ...DEFAULT_THRESHOLDS };
  for (const layer of layers) {
    if (!layer) continue;
    for (const tier of THRESHOLD_TIERS) {
      const percentKey = `${tier}Percent`;
      const tokensKey = `${tier}Tokens`;
      if (Object.hasOwn(layer, percentKey)) {
        delete merged[tokensKey];
        merged[percentKey] = layer[percentKey];
      }
      if (Object.hasOwn(layer, tokensKey)) {
        delete merged[percentKey];
        merged[tokensKey] = layer[tokensKey];
      }
    }
  }
  return merged;
}

function validateConfigPath(configDir, configPath) {
  const dirStat = lstatSync(configDir);
  if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) {
    throw new Error("config directory must be a regular, non-symlink directory");
  }
  const stat = lstatSync(configPath);
  if (!stat.isFile() || stat.isSymbolicLink()) {
    throw new Error("config must be a regular, non-symlink file");
  }
}

function loadConfigLayer(configPath) {
  if (!existsSync(configPath)) {
    return null;
  }
  validateConfigPath(dirname(configPath), configPath);
  return {
    path: configPath,
    ...parseContextHandoffConfig(readFileSync(configPath, "utf-8"), configPath),
  };
}

async function validateConfigPathAsync(configDir, configPath) {
  const dirStat = await lstat(configDir);
  if (!dirStat.isDirectory() || dirStat.isSymbolicLink()) {
    throw new Error("config directory must be a regular, non-symlink directory");
  }
  const stat = await lstat(configPath);
  if (!stat.isFile() || stat.isSymbolicLink()) {
    throw new Error("config must be a regular, non-symlink file");
  }
}

// Async twin of loadConfigLayer (see findRepositoryRootAsync above for why).
async function loadConfigLayerAsync(configPath) {
  if (!(await existsAsync(configPath))) {
    return null;
  }
  await validateConfigPathAsync(dirname(configPath), configPath);
  return {
    path: configPath,
    ...parseContextHandoffConfig(await readFile(configPath, "utf-8"), configPath),
  };
}

// Candidate config layer paths (user first, then repo), whether or not the
// files currently exist. The extension watches these for live reloads.
export async function contextHandoffConfigPathsAsync(startDir, options = {}) {
  const repositoryRoot = await findRepositoryRootAsync(startDir);
  const home = options.homeDir ?? homedir();
  return [
    home ? join(home, USER_CONFIG_RELATIVE_PATH) : null,
    repositoryRoot ? join(repositoryRoot, CONFIG_RELATIVE_PATH) : null,
  ].filter(Boolean);
}

export function defaultConfig(configPath = null) {
  return {
    mode: DEFAULT_HANDOFF_MODE,
    nativePressure: DEFAULT_NATIVE_PRESSURE,
    thresholds: DEFAULT_THRESHOLDS,
    eventLog: DEFAULT_EVENT_LOG_THRESHOLDS,
    configPath,
    warning: null,
  };
}

export function loadContextHandoffConfig(startDir, options = {}) {
  const repositoryRoot = findRepositoryRoot(startDir);
  const home = options.homeDir ?? homedir();
  const userConfigPath = home ? join(home, USER_CONFIG_RELATIVE_PATH) : null;
  const repoConfigPath = repositoryRoot ? join(repositoryRoot, CONFIG_RELATIVE_PATH) : null;
  const configPath = repoConfigPath && existsSync(repoConfigPath)
    ? repoConfigPath
    : userConfigPath && existsSync(userConfigPath)
      ? userConfigPath
      : null;
  if (!repoConfigPath && !userConfigPath) {
    return defaultConfig();
  }
  try {
    const userConfig = userConfigPath ? loadConfigLayer(userConfigPath) : null;
    const repoConfig = repoConfigPath ? loadConfigLayer(repoConfigPath) : null;
    const thresholds = validateThresholds(
      mergeThresholdConfigs(userConfig?.thresholds, repoConfig?.thresholds),
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const mode = validateHandoffMode(
      repoConfig?.mode ?? userConfig?.mode ?? DEFAULT_HANDOFF_MODE,
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const nativePressure = validateNativePressure(
      repoConfig?.nativePressure ?? userConfig?.nativePressure ?? DEFAULT_NATIVE_PRESSURE,
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const eventLog = validateEventLogThresholds(
      { ...userConfig?.eventLog, ...repoConfig?.eventLog },
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    return {
      mode,
      nativePressure,
      thresholds,
      eventLog,
      configPath: repoConfig?.path || userConfig?.path || null,
      warning: null,
    };
  } catch (error) {
    return {
      mode: DEFAULT_HANDOFF_MODE,
      nativePressure: DEFAULT_NATIVE_PRESSURE,
      thresholds: DEFAULT_THRESHOLDS,
      eventLog: DEFAULT_EVENT_LOG_THRESHOLDS,
      configPath,
      warning:
        "Invalid context-handoff config; using defaults " +
        `(${DEFAULT_HANDOFF_MODE}; ${DEFAULT_THRESHOLDS.softPercent}%/` +
        `${DEFAULT_THRESHOLDS.hardPercent}%/${DEFAULT_THRESHOLDS.forcePercent}%): ` +
        describeError(error),
    };
  }
}

// Async twin of loadContextHandoffConfig -- identical logic and return shape,
// but every fs call is a non-blocking fs/promises equivalent. This is the
// variant extension.mjs's load-time initialization uses (see
// findRepositoryRootAsync above): it is fired fire-and-forget alongside
// joinSession() rather than blocking the event loop before it, per a
// companion investigation's finding that synchronous load-time I/O -- even
// a bounded, spawn-free one like this directory walk -- gates the
// extension-readiness handshake. The synchronous loadContextHandoffConfig
// above is unchanged and remains the entry point for handoff-cli.mjs and
// existing tests, where blocking a short-lived process is harmless.
export async function loadContextHandoffConfigAsync(startDir, options = {}) {
  const repositoryRoot = await findRepositoryRootAsync(startDir);
  const home = options.homeDir ?? homedir();
  const userConfigPath = home ? join(home, USER_CONFIG_RELATIVE_PATH) : null;
  const repoConfigPath = repositoryRoot ? join(repositoryRoot, CONFIG_RELATIVE_PATH) : null;
  const configPath = repoConfigPath && (await existsAsync(repoConfigPath))
    ? repoConfigPath
    : userConfigPath && (await existsAsync(userConfigPath))
      ? userConfigPath
      : null;
  if (!repoConfigPath && !userConfigPath) {
    return defaultConfig();
  }
  try {
    const userConfig = userConfigPath ? await loadConfigLayerAsync(userConfigPath) : null;
    const repoConfig = repoConfigPath ? await loadConfigLayerAsync(repoConfigPath) : null;
    const thresholds = validateThresholds(
      mergeThresholdConfigs(userConfig?.thresholds, repoConfig?.thresholds),
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const mode = validateHandoffMode(
      repoConfig?.mode ?? userConfig?.mode ?? DEFAULT_HANDOFF_MODE,
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const nativePressure = validateNativePressure(
      repoConfig?.nativePressure ?? userConfig?.nativePressure ?? DEFAULT_NATIVE_PRESSURE,
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    const eventLog = validateEventLogThresholds(
      { ...userConfig?.eventLog, ...repoConfig?.eventLog },
      repoConfig?.path || userConfig?.path || CONFIG_RELATIVE_PATH,
    );
    return {
      mode,
      nativePressure,
      thresholds,
      eventLog,
      configPath: repoConfig?.path || userConfig?.path || null,
      warning: null,
    };
  } catch (error) {
    return {
      mode: DEFAULT_HANDOFF_MODE,
      nativePressure: DEFAULT_NATIVE_PRESSURE,
      thresholds: DEFAULT_THRESHOLDS,
      eventLog: DEFAULT_EVENT_LOG_THRESHOLDS,
      configPath,
      warning:
        "Invalid context-handoff config; using defaults " +
        `(${DEFAULT_HANDOFF_MODE}; ${DEFAULT_THRESHOLDS.softPercent}%/` +
        `${DEFAULT_THRESHOLDS.hardPercent}%/${DEFAULT_THRESHOLDS.forcePercent}%): ` +
        describeError(error),
    };
  }
}
