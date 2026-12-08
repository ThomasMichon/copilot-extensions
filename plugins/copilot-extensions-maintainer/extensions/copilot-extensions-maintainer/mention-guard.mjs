import { spawn } from "node:child_process";
import { access as fsAccess, open as fsOpen, realpath as fsRealpath, stat as fsStat } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve, sep } from "node:path";
import { performance } from "node:perf_hooks";

export const DECISION_BUDGET_MS = 1500;
export const SKIPPED_MESSAGE = "[copilot-extensions-maintainer] mention guard unavailable; skipped\n";

const MAX_KILLSWITCH_BYTES = 16 * 1024;
const DEFAULT_READ_LIMIT = 200_000;
const KILLSWITCH_CONTRACT_ID = "copilot-extensions.pretool-killswitch";

// Case-insensitive match including Unicode i-folding (U+0130/U+0131) and Unicode word boundary.
const MENTION_RE = /@cop[i\u0130\u0131]lot(?![\p{L}\p{N}_-])/iu;
const REPO_URL_RE = /github\.com[:/]([^/\s]+)\/([^/\s]+?)\/?$/i;
const ASSIGNMENT_RE = /^[A-Za-z_][A-Za-z0-9_]*=/;
const UNEXPANDED_REF_RE = /\$\{|\$\(|\$[A-Za-z_]|`/;
const FETCH_MARKER_RE = /^\(fetch\)(?:\s|$)/;

const SUPPORTED_TOOLS = new Set(["bash", "powershell"]);
const STATEMENT_SEPARATORS = new Set([";", "&", "&&", "||", "|", "\n"]);
const PAREN_REDIR = new Set(["(", ")", "<", ">"]);
const PUNCTUATION = new Set(["(", ")", ";", "<", ">", "|", "&"]);
const WHITESPACE = new Set([" ", "\t", "\r", "\n"]);
const WRITE_SUBCOMMANDS = new Set([
  "pr\0comment", "issue\0comment", "pr\0review",
  "pr\0create", "pr\0edit", "issue\0create", "issue\0edit",
]);
const INLINE_BODY_FLAGS = new Set(["--body", "-b"]);
const FILE_BODY_FLAGS = new Set(["--body-file"]);
const BODY_FIELD_FLAGS = new Set(["-f", "-F", "--field", "--raw-field"]);
const GIT_ENV_STRIP = new Set([
  "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
]);
const UNSCANNABLE = Symbol("unscannable");

const DENY_MENTION = {
  permissionDecision: "deny",
  permissionDecisionReason:
    "DENIED: an @copilot mention in a GitHub PR/issue comment or review does not " +
    "nudge the review bot -- it delegates to the separate Copilot cloud coding " +
    "agent, which will push its own unreviewed commits to the PR branch. The " +
    "review bot already re-runs on every push; just push a commit for a fresh " +
    "verdict, or post the comment without the mention.",
  decision: "deny",
  message: "DENIED: do not @-mention copilot in a PR/issue comment or review.",
};

const DENY_UNSCANNABLE = {
  permissionDecision: "deny",
  permissionDecisionReason:
    "DENIED: this publishes a PR/issue comment or review body this guard cannot " +
    "fully inspect within its decision budget (including stdin, unresolved input, " +
    "or a slow file). Write the body to a local file (--body-file <path>) or pass " +
    'it inline (--body "...") so it can be scanned for an @copilot mention.',
  decision: "deny",
  message: "DENIED: PR/issue body text cannot be fully scanned.",
};

const strictDecoder = new TextDecoder("utf-8", { fatal: true });
const replaceDecoder = new TextDecoder("utf-8", { fatal: false });

const isPlainObject = value => value !== null && typeof value === "object" && !Array.isArray(value);

function expandUser(raw, home = homedir()) {
  if (raw === "~") return home;
  if (raw.startsWith("~/") || raw.startsWith("~\\")) return join(home, raw.slice(2));
  return raw;
}

const WIN32_EXTENDED_REGULAR_RE = /^\\\\\?\\(?:[A-Za-z]:\\|UNC\\[^\\]+\\[^\\]+(?:\\|$))/i;

function isAbsolutePath(raw, platform = process.platform) {
  if (typeof raw !== "string" || !raw) return false;
  if (platform === "win32") {
    return (
      WIN32_EXTENDED_REGULAR_RE.test(raw) ||
      /^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+(?:[\\/]|$))/.test(raw)
    );
  }
  return isAbsolute(raw);
}

function isDisallowedDevicePath(resolved) {
  return /^\\\\[.?]\\/.test(resolved) && !WIN32_EXTENDED_REGULAR_RE.test(resolved);
}

export function rebaseRelativePath(cwd, filePath, platform = process.platform) {
  if (!cwd || isAbsolutePath(filePath, platform)) return filePath;
  if (platform === "win32") {
    // Rooted drive-less path (`\foo` or `/foo`): anchor to cwd's drive or UNC root.
    if (/^[\\/]/.test(filePath)) {
      const drive = /^([A-Za-z]:)[\\/]/.exec(cwd);
      if (drive) return `${drive[1]}${filePath}`;
      const unc = /^([\\/]{2}[^\\/]+[\\/][^\\/]+)/.exec(cwd);
      if (unc) return `${unc[1]}${filePath}`;
      return null;
    }
    // Drive-relative path (`C:foo`): only unambiguous when cwd is on the same drive.
    const driveRel = /^([A-Za-z]):(?![\\/])(.*)$/.exec(filePath);
    if (driveRel) {
      const cwdDrive = /^([A-Za-z]):[\\/]/.exec(cwd);
      if (!cwdDrive || cwdDrive[1].toLowerCase() !== driveRel[1].toLowerCase()) return null;
      const rel = driveRel[2];
      if (!rel) return cwd;
      const needsSep = !cwd.endsWith("/") && !cwd.endsWith("\\");
      return needsSep ? `${cwd}${sep}${rel}` : `${cwd}${rel}`;
    }
  }
  // Concatenate without lexically collapsing `..` across symlinks, matching OS/Path(cwd) / path.
  const needsSep = platform === "win32"
    ? (!cwd.endsWith("/") && !cwd.endsWith("\\"))
    : !cwd.endsWith("/");
  return needsSep ? `${cwd}${sep}${filePath}` : `${cwd}${filePath}`;
}

function raceDeadline(promise, deadlineMs, fallback) {
  if (deadlineMs === undefined || !Number.isFinite(deadlineMs)) return promise;
  const remaining = deadlineMs - performance.now();
  if (remaining <= 0) {
    promise.catch(() => {});
    return Promise.resolve(fallback);
  }
  let timer;
  const timeout = new Promise(resolvePromise => {
    timer = setTimeout(() => resolvePromise(fallback), remaining);
    timer.unref?.();
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

async function resolvePhysicalAsync(raw, deadlineMs) {
  // Let the OS resolve symlinks before collapsing any `..` segments when `raw` exists.
  const direct = await raceDeadline(fsRealpath(raw).catch(() => undefined), deadlineMs, null);
  if (direct === null) return null;
  if (typeof direct === "string") return direct;
  let current = resolve(raw);
  const tail = [];
  for (let depth = 0; depth < 128; depth++) {
    if (deadlineMs !== undefined && performance.now() >= deadlineMs) return null;
    const real = await raceDeadline(fsRealpath(current).catch(() => undefined), deadlineMs, null);
    if (real === null) return null;
    if (typeof real === "string") {
      return tail.length ? join(real, ...tail.reverse()) : real;
    }
    const parent = dirname(current);
    if (parent === current) return resolve(raw);
    tail.push(basename(current));
    current = parent;
  }
  return resolve(raw);
}

function tokenBasename(token) {
  const normalized = token.replaceAll("\\", "/");
  const idx = normalized.lastIndexOf("/");
  return (idx >= 0 ? normalized.slice(idx + 1) : normalized).toLowerCase();
}

export function parseGitHubRepo(url) {
  const match = REPO_URL_RE.exec(url);
  if (!match) return null;
  let [, owner, repo] = match;
  if (repo.toLowerCase().endsWith(".git")) repo = repo.slice(0, -4);
  return `${owner}/${repo}`.toLowerCase();
}

export async function isKillswitchActive(
  env = process.env,
  { home = homedir(), platform = process.platform, deadlineMs } = {},
) {
  if (env.COPILOT_EXTENSIONS_CONTEXT?.trim()) return false;
  const override = env.PRETOOL_KILLSWITCH_STATE_FILE;
  let statePath;
  if (override) {
    const expanded = expandUser(override, home);
    if (!isAbsolutePath(expanded, platform)) return false;
    statePath = expanded;
  } else {
    const durable = env.COPILOT_EXTENSIONS_DURABLE_HOME?.trim();
    if (durable) {
      const expanded = expandUser(durable, home);
      if (!isAbsolutePath(expanded, platform)) return false;
      statePath = join(expanded, "killSwitches", "pretool-killswitch.json");
    } else {
      statePath = join(home, ".copilot-extensions", "killSwitches", "pretool-killswitch.json");
    }
  }
  try {
    const content = await readBounded(statePath, {
      limit: MAX_KILLSWITCH_BYTES,
      byteLimit: MAX_KILLSWITCH_BYTES,
      deadlineMs,
      strict: true,
    });
    if (content === null) return false;
    const text = content.replace(/^\uFEFF/, "");
    const state = JSON.parse(text);
    if (!isPlainObject(state) || typeof state.active !== "boolean") return false;
    if ("contract" in state) {
      const contract = state.contract;
      if (
        !isPlainObject(contract) ||
        contract.id !== KILLSWITCH_CONTRACT_ID ||
        !Number.isInteger(contract.version) ||
        contract.version !== 1
      ) {
        return false;
      }
    }
    return state.active === true;
  } catch {
    return false;
  }
}

export function splitUnquotedNewlines(command) {
  const lines = [];
  let current = "";
  let quote = null;
  let escaped = false;
  for (let i = 0; i < command.length; i++) {
    const ch = command[i];
    if (escaped) {
      current += ch;
      escaped = false;
      continue;
    }
    if (ch === "\\" && quote !== "'") {
      current += ch;
      escaped = true;
      continue;
    }
    if (quote) {
      current += ch;
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === "'" || ch === '"') {
      quote = ch;
      current += ch;
      continue;
    }
    if (ch === "\n") {
      lines.push(current);
      current = "";
      continue;
    }
    current += ch;
  }
  lines.push(current);
  return lines;
}

// Mirrors `shlex.shlex(line, posix=True, punctuation_chars="();<>|&")`
// with `whitespace_split = True`.
function tokenizePosixShlex(line) {
  const tokens = [];
  let token = "";
  let state = " ";
  let quoted = false;
  let i = 0;

  while (i < line.length) {
    const ch = line[i];
    if (state === " ") {
      if (WHITESPACE.has(ch)) {
        i++;
      } else if (ch === "#") {
        // Comments run through the next newline, matching shlex.readline().
        const nl = line.indexOf("\n", i + 1);
        if (nl < 0) break;
        i = nl + 1;
      } else if (PUNCTUATION.has(ch)) {
        token = ch;
        state = "c";
        i++;
      } else if (ch === "'" || ch === '"') {
        state = ch;
        quoted = true;
        i++;
      } else if (ch === "\\") {
        if (i + 1 >= line.length) throw new SyntaxError("no escaped character");
        token = line[i + 1];
        state = "a";
        i += 2;
      } else {
        token = ch;
        state = "a";
        i++;
      }
    } else if (state === "c") {
      if (PUNCTUATION.has(ch)) {
        token += ch;
        i++;
      } else {
        tokens.push(token);
        token = "";
        state = " ";
      }
    } else if (state === "a") {
      if (WHITESPACE.has(ch)) {
        tokens.push(token);
        token = "";
        quoted = false;
        state = " ";
        i++;
      } else if (PUNCTUATION.has(ch)) {
        tokens.push(token);
        token = "";
        quoted = false;
        state = " ";
      } else if (ch === "'" || ch === '"') {
        state = ch;
        quoted = true;
        i++;
      } else if (ch === "\\") {
        if (i + 1 >= line.length) throw new SyntaxError("no escaped character");
        token += line[i + 1];
        i += 2;
      } else {
        token += ch;
        i++;
      }
    } else if (state === "'") {
      if (ch === "'") {
        state = "a";
      } else {
        token += ch;
      }
      i++;
    } else if (state === '"') {
      if (ch === '"') {
        state = "a";
        i++;
      } else if (ch === "\\") {
        if (i + 1 >= line.length) throw new SyntaxError("no closing quotation");
        const next = line[i + 1];
        if (next === '"' || next === "\\") token += next;
        else token += "\\" + next;
        i += 2;
      } else {
        token += ch;
        i++;
      }
    }
  }
  if (state === "'" || state === '"') throw new SyntaxError("no closing quotation");
  if (token.length > 0 || quoted) tokens.push(token);
  return tokens;
}

function stripLeadingPrefixes(rawTokens) {
  const tokens = rawTokens.slice();
  while (tokens.length) {
    while (tokens.length && ASSIGNMENT_RE.test(tokens[0])) tokens.shift();
    if (!tokens.length) break;
    const executable = tokenBasename(tokens[0]);
    if (executable === "env" || executable === "env.exe") {
      tokens.shift();
      while (tokens.length && (tokens[0].startsWith("-") || ASSIGNMENT_RE.test(tokens[0]))) {
        tokens.shift();
      }
      continue;
    }
    if (executable === "command" || executable === "command.exe") {
      tokens.shift();
      while (tokens.length && tokens[0].startsWith("-")) tokens.shift();
      continue;
    }
    break;
  }
  return tokens;
}

export function splitStatements(command) {
  const statements = [];
  for (const line of splitUnquotedNewlines(command)) {
    let tokens;
    try {
      tokens = tokenizePosixShlex(line);
    } catch {
      continue;
    }
    let current = [];
    for (const tok of tokens) {
      if (STATEMENT_SEPARATORS.has(tok) || PAREN_REDIR.has(tok)) {
        if (current.length) {
          statements.push(current);
          current = [];
        }
        continue;
      }
      current.push(tok);
    }
    if (current.length) statements.push(current);
  }
  return statements.map(stripLeadingPrefixes);
}

function isGh(tokens) {
  if (!tokens.length) return false;
  const base = tokenBasename(tokens[0]);
  return base === "gh" || base === "gh.exe";
}

function hasWriteSubcommand(tokens) {
  const lowered = tokens.slice(1).map(t => t.toLowerCase());
  for (let i = 0; i < lowered.length - 1; i++) {
    if (WRITE_SUBCOMMANDS.has(`${lowered[i]}\0${lowered[i + 1]}`)) return true;
  }
  return false;
}

function isApiCommentOrReviewWrite(tokens) {
  const rest = tokens.slice(1);
  if (!rest.some(t => t.toLowerCase() === "api")) return false;
  const hasBodyField = rest.some((tok, idx) =>
    (BODY_FIELD_FLAGS.has(tok) && idx + 1 < rest.length && rest[idx + 1].startsWith("body=")) ||
    ((tok.startsWith("-f") || tok.startsWith("-F") || tok.startsWith("--field=") || tok.startsWith("--raw-field=")) &&
      tok.includes("body=")),
  );
  const hasInput = rest.some(tok => tok === "--input" || tok.startsWith("--input="));
  if (!hasBodyField && !hasInput) return false;
  return rest.some(
    tok => !tok.startsWith("-") && (
      tok.includes("/comments") || tok.includes("/reviews") ||
      tok.includes("/issues") || tok.includes("/pulls")
    ),
  );
}

function isCreateSubcommand(tokens) {
  const lowered = tokens.slice(1).map(t => t.toLowerCase());
  for (let i = 0; i < lowered.length - 1; i++) {
    if ((lowered[i] === "pr" || lowered[i] === "issue") && lowered[i + 1] === "create") return true;
  }
  return false;
}

export function publicationStatements(command) {
  return splitStatements(command).filter(
    tokens => isGh(tokens) && (hasWriteSubcommand(tokens) || isApiCommentOrReviewWrite(tokens)),
  );
}

function codePointCount(text) {
  let count = 0;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff && i + 1 < text.length) {
      const next = text.charCodeAt(i + 1);
      if (next >= 0xdc00 && next <= 0xdfff) i++;
    }
    count++;
  }
  return count;
}

async function readBounded(
  filePath,
  { limit = DEFAULT_READ_LIMIT, byteLimit = limit * 4 + 4, deadlineMs, strict = false, cwd = null } = {},
) {
  const remaining = deadlineMs !== undefined ? deadlineMs - performance.now() : Infinity;
  if (remaining <= 0) return null;
  const resolved = rebaseRelativePath(cwd, filePath);
  // Device and pipe paths (such as Windows \\.\pipe\...) are non-regular and unscannable,
  // while extended-length drive/UNC regular paths (\\?\C:\..., \\?\UNC\...) stay allowed.
  if (!resolved || isDisallowedDevicePath(resolved)) return null;
  let handle = null;
  let timedOut = false;

  const reader = (async () => {
    try {
      const info = await fsStat(resolved);
      if (!info.isFile()) return null;
      if (timedOut || (deadlineMs !== undefined && performance.now() >= deadlineMs)) return null;
      handle = await fsOpen(resolved, "r");
      if (timedOut) {
        await handle.close().catch(() => {});
        return null;
      }
      const chunks = [];
      let totalBytes = 0;
      const buf = Buffer.allocUnsafe(Math.min(65536, byteLimit + 1));
      while (totalBytes <= byteLimit) {
        if (timedOut || (deadlineMs !== undefined && performance.now() >= deadlineMs)) return null;
        const { bytesRead } = await handle.read(buf, 0, Math.min(buf.length, byteLimit + 1 - totalBytes), null);
        if (bytesRead === 0) break;
        chunks.push(Buffer.from(buf.subarray(0, bytesRead)));
        totalBytes += bytesRead;
      }
      if (totalBytes > byteLimit) return null;
      const raw = Buffer.concat(chunks, totalBytes);
      const decoded = (strict ? strictDecoder : replaceDecoder).decode(raw);
      const text = decoded.replace(/\r\n?/g, "\n");
      return codePointCount(text) <= limit ? text : null;
    } catch {
      return null;
    } finally {
      if (handle) {
        const toClose = handle;
        handle = null;
        await toClose.close().catch(() => {});
      }
    }
  })();

  if (!Number.isFinite(remaining)) return reader;

  let timer;
  const timeoutPromise = new Promise(resolvePromise => {
    timer = setTimeout(() => {
      timedOut = true;
      if (handle) {
        const toClose = handle;
        handle = null;
        toClose.close().catch(() => {});
      }
      resolvePromise(null);
    }, Math.max(0, remaining));
    timer.unref?.();
  });

  try {
    return await Promise.race([reader, timeoutPromise]);
  } finally {
    clearTimeout(timer);
  }
}

async function extractInputJsonBody(filePath, deadlineMs, cwd) {
  if (filePath === "-") return UNSCANNABLE;
  const content = await readBounded(filePath, { deadlineMs, strict: true, cwd });
  if (content === null) return UNSCANNABLE;
  try {
    const parsed = JSON.parse(content);
    if (!isPlainObject(parsed) || typeof parsed.body !== "string") return UNSCANNABLE;
    return parsed.body;
  } catch {
    return UNSCANNABLE;
  }
}

async function extractBodyText(tokens, deadlineMs, cwd) {
  const parts = [];
  let index = 1;
  while (index < tokens.length) {
    if (deadlineMs !== undefined && performance.now() >= deadlineMs) return UNSCANNABLE;
    const token = tokens[index];
    let matched = false;
    for (const flag of INLINE_BODY_FLAGS) {
      if (token === flag && index + 1 < tokens.length) {
        const value = tokens[index + 1];
        if (UNEXPANDED_REF_RE.test(value)) return UNSCANNABLE;
        parts.push(value);
        matched = true;
        break;
      }
      if (token.startsWith(`${flag}=`)) {
        const value = token.slice(flag.length + 1);
        if (UNEXPANDED_REF_RE.test(value)) return UNSCANNABLE;
        parts.push(value);
        matched = true;
        break;
      }
    }
    if (matched) {
      index += INLINE_BODY_FLAGS.has(token) ? 2 : 1;
      continue;
    }
    for (const flag of FILE_BODY_FLAGS) {
      if (token === flag && index + 1 < tokens.length) {
        const target = tokens[index + 1];
        if (target === "-") return UNSCANNABLE;
        const content = await readBounded(target, { deadlineMs, cwd });
        if (content === null) return UNSCANNABLE;
        parts.push(content);
        matched = true;
        break;
      }
      if (token.startsWith(`${flag}=`)) {
        const target = token.slice(flag.length + 1);
        if (target === "-") return UNSCANNABLE;
        const content = await readBounded(target, { deadlineMs, cwd });
        if (content === null) return UNSCANNABLE;
        parts.push(content);
        matched = true;
        break;
      }
    }
    if (matched) {
      index += FILE_BODY_FLAGS.has(token) ? 2 : 1;
      continue;
    }
    if (token === "--input" && index + 1 < tokens.length) {
      const result = await extractInputJsonBody(tokens[index + 1], deadlineMs, cwd);
      if (result === UNSCANNABLE) return UNSCANNABLE;
      parts.push(result);
      index += 2;
      continue;
    }
    if (token.startsWith("--input=")) {
      const result = await extractInputJsonBody(token.slice("--input=".length), deadlineMs, cwd);
      if (result === UNSCANNABLE) return UNSCANNABLE;
      parts.push(result);
      index += 1;
      continue;
    }
    let field = null;
    let consumed = 0;
    if (BODY_FIELD_FLAGS.has(token) && index + 1 < tokens.length) {
      field = tokens[index + 1];
      consumed = 2;
    } else {
      for (const flag of BODY_FIELD_FLAGS) {
        if (token.startsWith(`${flag}=`)) {
          field = token.slice(flag.length + 1);
          consumed = 1;
          break;
        }
      }
    }
    if (field !== null) {
      if (field.startsWith("body=")) {
        const value = field.slice("body=".length);
        if (value === "@-") return UNSCANNABLE;
        if (value.startsWith("@")) {
          const content = await readBounded(value.slice(1), { deadlineMs, cwd });
          if (content === null) return UNSCANNABLE;
          parts.push(content);
        } else if (UNEXPANDED_REF_RE.test(value)) {
          return UNSCANNABLE;
        } else {
          parts.push(value);
        }
      }
      index += consumed;
      continue;
    }
    if (token.startsWith("body=") && !tokens.slice(0, index).includes("-f")) {
      const value = token.slice("body=".length);
      if (UNEXPANDED_REF_RE.test(value)) return UNSCANNABLE;
      parts.push(value);
    }
    index += 1;
  }
  if (!parts.length) {
    if (isCreateSubcommand(tokens)) return UNSCANNABLE;
    return tokens.join(" ");
  }
  return parts.join("\n");
}

export async function commandPublishesCopilotMention(
  command, { statements = null, deadlineMs, cwd = null } = {},
) {
  const list = statements ?? publicationStatements(command);
  for (const tokens of list) {
    if (deadlineMs !== undefined && performance.now() >= deadlineMs) return "unscannable";
    const bodyText = await extractBodyText(tokens, deadlineMs, cwd);
    if (deadlineMs !== undefined && performance.now() >= deadlineMs) return "unscannable";
    if (bodyText === UNSCANNABLE) return "unscannable";
    if (MENTION_RE.test(bodyText)) return "mention";
  }
  return null;
}

export async function targetRepoFromManifest(pluginRoot, deadlineMs) {
  const content = await readBounded(join(pluginRoot, "plugin.json"), { deadlineMs, strict: true });
  if (content === null) return null;
  let manifest;
  try {
    manifest = JSON.parse(content);
  } catch {
    return null;
  }
  if (!isPlainObject(manifest)) return null;
  for (const key of ["repository", "homepage"]) {
    if (typeof manifest[key] === "string") {
      const repo = parseGitHubRepo(manifest[key]);
      if (repo) return repo;
    }
  }
  return null;
}

function cleanGitEnv(env = process.env, platform = process.platform) {
  const cleaned = {};
  for (const [key, value] of Object.entries(env)) {
    const normalized = platform === "win32" ? key.toUpperCase() : key;
    if (!GIT_ENV_STRIP.has(normalized) && value !== undefined) cleaned[key] = value;
  }
  return cleaned;
}

export function currentRepoCandidates(
  cwd, { deadlineMs, env = process.env, gitCommand = ["git", ["remote", "--verbose"]] } = {},
) {
  const remaining = deadlineMs !== undefined ? deadlineMs - performance.now() : DECISION_BUDGET_MS;
  if (remaining <= 0) return Promise.resolve([]);
  const [command, commandArgs] = gitCommand;
  return new Promise(resolvePromise => {
    let settled = false;
    let timedOut = false;
    const chunks = [];
    let totalBytes = 0;
    let child;
    const finish = value => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolvePromise(value);
    };
    try {
      child = spawn(command, commandArgs, {
        cwd: cwd || undefined,
        env: cleanGitEnv(env),
        windowsHide: true,
        stdio: ["ignore", "pipe", "ignore"],
      });
    } catch {
      return finish([]);
    }
    const timer = setTimeout(() => {
      timedOut = true;
      try { child.kill("SIGKILL"); } catch { try { child.kill(); } catch {} }
      finish([]);
    }, Math.max(1, remaining));
    timer.unref?.();

    child.stdout?.on("data", chunk => {
      if (totalBytes < 256 * 1024) {
        chunks.push(chunk);
        totalBytes += chunk.length;
      }
    });
    child.on("error", () => finish([]));
    child.on("close", code => {
      if (timedOut || code !== 0) return finish([]);
      const stdout = Buffer.concat(chunks).toString("utf8");
      const repos = [];
      const seen = new Set();
      for (const line of stdout.split(/\r?\n/)) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const match = /^(\S+)\s+(\S+)\s+(.+)$/.exec(trimmed);
        if (!match) continue;
        const [, remoteName, url, role] = match;
        if (!FETCH_MARKER_RE.test(role) || seen.has(remoteName)) continue;
        seen.add(remoteName);
        const repo = parseGitHubRepo(url);
        if (repo) repos.push(repo);
      }
      finish(repos);
    });
  });
}

export async function adoptingHarness(cwd, deadlineMs, env = process.env) {
  const raw = cwd || env.COPILOT_PROJECT_DIR;
  if (typeof raw !== "string" || !raw || !isAbsolutePath(raw)) return false;
  let current = await resolvePhysicalAsync(raw, deadlineMs);
  if (!current) return false;
  for (let depth = 0; depth < 128; depth++) {
    if (performance.now() >= deadlineMs) return false;
    const settingsDir = join(current, ".github", "copilot");
    const enabled = {};
    let found = false;
    for (const name of ["settings.json", "settings.local.json"]) {
      const candidate = join(settingsDir, name);
      const statResult = await raceDeadline(
        fsStat(candidate).then(info => info.isFile(), () => false),
        deadlineMs,
        null,
      );
      if (statResult === null) return false;
      if (!statResult) continue;
      found = true;
      const text = await readBounded(candidate, { deadlineMs, strict: true });
      if (text === null) return false;
      let parsed;
      try {
        parsed = JSON.parse(text);
      } catch {
        return false;
      }
      if (!isPlainObject(parsed)) return false;
      const plugins = parsed.enabledPlugins ?? {};
      if (!isPlainObject(plugins)) return false;
      Object.assign(enabled, plugins);
    }
    if (found) {
      return Object.entries(enabled).some(([key, value]) => {
        if (typeof key !== "string" || !key.startsWith("copilot-extensions-maintainer@")) return false;
        const suffix = key.slice("copilot-extensions-maintainer@".length);
        return Boolean(suffix) && value === true;
      });
    }
    const gitMarker = await raceDeadline(
      fsAccess(join(current, ".git")).then(() => true, () => false),
      deadlineMs,
      null,
    );
    if (gitMarker === null || gitMarker === true) return false;
    const parent = dirname(current);
    if (parent === current) return false;
    current = parent;
  }
  return false;
}

function quickIrrelevant(command) {
  if (command.includes("\\u")) return false;
  const folded = command.replace(/["'\\]/g, "").toLowerCase();
  if (!folded.includes("gh")) return true;
  return !(
    folded.includes("comment") || folded.includes("review") ||
    folded.includes("create") || folded.includes("edit") || folded.includes("api")
  );
}

export async function evaluateMentionGuard(
  input,
  {
    pluginRoot,
    env = process.env,
    budgetMs = DECISION_BUDGET_MS,
    includeLegacyFields = false,
  } = {},
) {
  if (!isPlainObject(input)) return {};
  const toolName = input.toolName;
  if (!SUPPORTED_TOOLS.has(toolName)) return {};

  let args = input.toolArgs ?? {};
  if (typeof args === "string") {
    try { args = JSON.parse(args); }
    catch { return {}; }
  }
  const command = isPlainObject(args) && typeof args.command === "string" ? args.command : "";
  if (!command || quickIrrelevant(command)) return {};

  const deadlineMs = performance.now() + budgetMs;
  if (await isKillswitchActive(env, { deadlineMs })) return {};

  const statements = publicationStatements(command);
  if (!statements.length) return {};

  const argCwd = isPlainObject(args) && typeof args.cwd === "string" && args.cwd ? args.cwd : null;
  const hookCwd =
    argCwd ||
    (typeof input.cwd === "string" && input.cwd ? input.cwd : null) ||
    (typeof input.workingDirectory === "string" && input.workingDirectory ? input.workingDirectory : null) ||
    env.COPILOT_PROJECT_DIR ||
    null;

  if (!await adoptingHarness(hookCwd, deadlineMs, env)) return {};
  const resolvedPluginRoot = env.COPILOT_PLUGIN_ROOT || pluginRoot;
  if (!resolvedPluginRoot) return {};
  const target = await targetRepoFromManifest(resolvedPluginRoot, deadlineMs);
  if (!target) return {};
  const candidates = await currentRepoCandidates(hookCwd, { deadlineMs, env });
  if (!candidates.includes(target)) return {};

  const reason = await commandPublishesCopilotMention(command, {
    statements, deadlineMs, cwd: hookCwd,
  });
  if (reason === "mention") {
    return includeLegacyFields
      ? { ...DENY_MENTION }
      : {
          permissionDecision: DENY_MENTION.permissionDecision,
          permissionDecisionReason: DENY_MENTION.permissionDecisionReason,
        };
  }
  if (reason === "unscannable") {
    return includeLegacyFields
      ? { ...DENY_UNSCANNABLE }
      : {
          permissionDecision: DENY_UNSCANNABLE.permissionDecision,
          permissionDecisionReason: DENY_UNSCANNABLE.permissionDecisionReason,
        };
  }
  return {};
}

export function createMentionGuardHook({
  pluginRoot,
  env = process.env,
  report = text => process.stderr.write(text),
} = {}) {
  return async input => {
    try {
      return await evaluateMentionGuard(input, { pluginRoot, env });
    } catch {
      try { report(SKIPPED_MESSAGE); } catch {}
      return {};
    }
  };
}
