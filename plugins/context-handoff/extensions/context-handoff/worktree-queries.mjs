// Read-only worktree, session, head-alignment, and hosting queries.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { basename, isAbsolute, join, posix, resolve, win32 } from "node:path";
import { execFileSync } from "node:child_process";
import { homedir } from "node:os";
import { AGENT_WORKTREES_QUERY_TIMEOUT_MS } from "./cli-timeouts.mjs";
import { collectLocalIntentFacts } from "./intent-goal.mjs";
import { cliJson, describeCliError, isProcessAlive, runCli } from "./cli-runner.mjs";

export function agentDispatchAvailable() {
  try {
    runCli("agent-dispatch", ["health"], { // marketplace-isolation: allow agent-dispatch-management
      timeout: 5000,
      stdio: "ignore",
    });
    return true;
  } catch {
    return false;
  }
}

// Resolve an agent-worktrees identity value (null on miss). A sessionId is
// passed binding-first so a bare-resumed session (cwd=HOME) still resolves its
// worktree from the session->worktree binding rather than the HOME cwd.
export function agentWorktreesGet(key, cwd, sessionId, execute = runCli) {
  return agentWorktreesGetResult(key, cwd, sessionId, execute).value;
}

export function agentWorktreesGetResult(
  key, cwd, sessionId, execute = runCli,
) {
  const argv = ["get", key];
  if (sessionId) argv.push("--session-id", sessionId);
  try {
    const out = execute("agent-worktrees", argv, {
      cwd,
      timeout: AGENT_WORKTREES_QUERY_TIMEOUT_MS,
    }).trim();
    if (out) return { value: out, error: null };
    return {
      value: null,
      error:
        `agent-worktrees get ${key} returned an empty result for cwd ` +
        `${cwd || process.cwd()}${sessionId ? ` and session ${sessionId}` : ""}`,
    };
  } catch (error) {
    const detail = (
      error?.stderr || error?.stdout || error?.message || String(error)
    ).toString().trim();
    return {
      value: null,
      error:
        `agent-worktrees get ${key} failed` +
        (detail ? `: ${detail}` : ""),
    };
  }
}

export function safePathSegment(value) {
  return String(value || "unknown")
    .replace(/[^A-Za-z0-9._-]/g, "_")
    .slice(0, 160) || "unknown";
}

export function normalizeHandoffTitle(value) {
  return String(value || "")
    .replace(/\0/g, "")
    .replace(/[\r\n\t]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

export function sessionBindingForSession(
  sessionId, cwd, execute = runCli,
) {
  if (!sessionId) return { found: false, session_id: null };
  try {
    const raw = execute(
      "agent-worktrees",
      ["session-binding", "--session-id", sessionId, "--json"],
      { cwd, timeout: AGENT_WORKTREES_QUERY_TIMEOUT_MS },
    );
    const parsed = JSON.parse(raw);
    return parsed?.found
      ? parsed
      : { found: false, session_id: sessionId };
  } catch {
    return { found: false, session_id: sessionId };
  }
}

function processAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

export function worktreeInfo(cwd, sid, get = agentWorktreesGet) {
  const wtDir = get("worktree-dir", cwd, sid);
  const worktree = wtDir ? basename(wtDir) : null;
  const stateDir = get("worktree-state-dir", cwd, sid);
  return { wtDir, worktree, stateDir };
}

export function collectAdvisoryGitFacts(
  cwd = process.cwd(),
  execute = execFileSync,
) {
  const git = (args) => {
    try {
      return execute("git", args, {
        cwd,
        timeout: 5000,
        encoding: "utf-8",
      }).trim() || null;
    } catch {
      return null;
    }
  };
  return {
    branch: git(["rev-parse", "--abbrev-ref", "HEAD"]),
    repo: git(["remote", "get-url", "origin"]),
    status: git(["status", "--short"]),
  };
}

export function collectCliHandoffFacts(cwd, sid) {
  const info = worktreeInfo(cwd, sid);
  const git = collectAdvisoryGitFacts(cwd);
  return {
    sessionId: sid || null,
    cwd,
    worktree: info.worktree,
    worktreeDir: info.wtDir,
    stateDir: info.stateDir,
    branch: git.branch,
    repo: git.repo,
    gitStatus: git.status,
    sessionBinding: sessionBindingForSession(sid, cwd),
    intentContinuity: collectLocalIntentFacts(info.wtDir || cwd, runCli, sid),
    generatedAt: new Date().toISOString(),
  };
}


export function handoffDirFor(cwd, sid, get = agentWorktreesGet) {
  const stateDir = get("worktree-state-dir", cwd, sid);
  return stateDir ? join(stateDir, "handoff") : null;
}

function normalizeRegisteredRepoPath(raw) {
  if (!raw || typeof raw !== "string") return null;
  if (!raw.startsWith("~")) return raw;
  const suffix = raw.slice(1).replace(/^[\\/]+/, "");
  return suffix ? join(homedir(), suffix) : homedir();
}

function registeredRepoPaths(paths = {}) {
  const candidates = [];
  for (const raw of Object.values(paths || {})) {
    const candidate = normalizeRegisteredRepoPath(raw);
    if (candidate && existsSync(candidate)) candidates.push(candidate);
  }
  return candidates;
}

function knownHandoffSearchRoots(cwd, execute = runCli) {
  let reposJson;
  try {
    reposJson = cliJson(
      "agent-worktrees",
      ["repos", "list", "--class", "worktree", "--json"],
      cwd,
      AGENT_WORKTREES_QUERY_TIMEOUT_MS,
      execute,
    );
  } catch {
    return [];
  }
  const roots = new Set();
  for (const repo of reposJson?.repos || []) {
    for (const anchorPath of registeredRepoPaths(repo?.paths)) {
      roots.add(anchorPath);
      try {
        const listed = cliJson(
          "agent-worktrees",
          ["list", "--all", "--json"],
          anchorPath,
          AGENT_WORKTREES_QUERY_TIMEOUT_MS,
          execute,
        );
        for (const worktree of listed?.worktrees || []) {
          if (worktree?.path) roots.add(worktree.path);
        }
      } catch {
        // Best-effort enumeration: the anchor namespace still covers adopted
        // anchors even when the per-project worktree listing is unavailable.
      }
    }
  }
  return [...roots];
}

function discoverFileHandoffPath(
  cwd,
  handoffId,
  execute = runCli,
) {
  const filename = `${safePathSegment(handoffId)}.json`;
  const visitedStateDirs = new Set();
  for (const root of knownHandoffSearchRoots(cwd, execute)) {
    const resolution = agentWorktreesGetResult(
      "worktree-state-dir",
      root,
      null,
      execute,
    );
    const stateDir = resolution.value;
    if (!stateDir || visitedStateDirs.has(stateDir)) continue;
    visitedStateDirs.add(stateDir);
    const candidate = join(stateDir, "handoff", filename);
    if (existsSync(candidate)) return candidate;
  }
  return null;
}

function knownWorktreeRows(cwd, execute = runCli) {
  let reposJson;
  try {
    reposJson = cliJson(
      "agent-worktrees",
      ["repos", "list", "--class", "worktree", "--json"],
      cwd,
      AGENT_WORKTREES_QUERY_TIMEOUT_MS,
      execute,
    );
  } catch {
    return [];
  }
  const rows = new Map();
  for (const repo of reposJson?.repos || []) {
    for (const anchorPath of registeredRepoPaths(repo?.paths)) {
      let listed;
      try {
        listed = cliJson(
          "agent-worktrees",
          ["list", "--all", "--json"],
          anchorPath,
          AGENT_WORKTREES_QUERY_TIMEOUT_MS,
          execute,
        );
      } catch {
        continue;
      }
      for (const worktree of listed?.worktrees || []) {
        if (!worktree?.id || !worktree?.path) continue;
        const key = [
          worktree.machine || "",
          worktree.repo || repo?.name || "",
          worktree.id,
        ].join(":");
        if (!rows.has(key)) rows.set(key, worktree);
      }
    }
  }
  return [...rows.values()];
}

function normalizeComparePath(value) {
  if (!value) return "";
  let normalized = String(value).trim().replace(/[\\/]+/g, "/");
  normalized = normalized.replace(/\/+$/, "");
  return process.platform === "win32"
    ? normalized.toLowerCase()
    : normalized;
}

export function readStatusMonitorRegistry(home = homedir()) {
  const dir = join(home, ".agent-worktrees", "status-monitor.d"); // marketplace-isolation: allow agent-worktrees-management
  const entries = {};
  if (!existsSync(dir)) return entries;
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    try {
      entries[name] = readFileSync(path, "utf-8").trim();
    } catch {
      // Best-effort diagnostic only.
    }
  }
  return entries;
}

export function checkHeadAlignment(cwd, execute = runCli) {
  const worktrees = knownWorktreeRows(cwd, execute);
  const registry = readStatusMonitorRegistry();
  const findings = [];
  for (const worktree of worktrees) {
    let head;
    try {
      head = cliJson(
        "agent-worktrees",
        ["head-session", "--worktree", worktree.id, "--json"],
        cwd,
        AGENT_WORKTREES_QUERY_TIMEOUT_MS,
        execute,
      );
    } catch (error) {
      findings.push({
        reason: "head-query-failed",
        worktree,
        error: describeCliError(error),
      });
      continue;
    }
    const pending = Array.isArray(head?.pending_handoffs) ? head.pending_handoffs : [];
    if (!pending.length) continue;
    const monitorSession = `wt-${worktree.id}`;
    const registeredPath = registry[monitorSession] || null;
    const expectedPath = worktree.path || null;
    const pathMatches = registeredPath
      ? normalizeComparePath(registeredPath) === normalizeComparePath(expectedPath)
      : null;
    if (!registeredPath) {
      findings.push({
        reason: "pending-handoff-unregistered",
        worktree,
        head,
        monitorSession,
        monitorPath: null,
      });
      continue;
    }
    if (!pathMatches) {
      findings.push({
        reason: "pending-handoff-registry-path-mismatch",
        worktree,
        head,
        monitorSession,
        monitorPath: registeredPath,
      });
    }
  }
  return {
    ok: true,
    checked: worktrees.length,
    findings,
  };
}

export function retryStoredHandoffCutover(cwd, sid, execute = runCli) {
  if (!sid) {
    return {
      ok: false,
      error: "retry-cutover requires --session-id or COPILOT_AGENT_SESSION_ID",
    };
  }
  const admission = checkRepositoryHosting(cwd, execute);
  if (!admission.ok) return admission;
  try {
    return cliJson(
      "agent-worktrees",
      ["handoff-cutover", "--retry", "--session-id", sid, "--json"],
      cwd,
      30000,
      execute,
    );
  } catch (error) {
    return {
      ok: false,
      error: describeCliError(error) || "Could not retry handoff cutover.",
    };
  }

}

export function checkRepositoryHosting(cwd, execute = runCli) {
  try {
    const policy = JSON.parse(execute(
      "agent-worktrees",
      ["agent-policy", "check", "--path", cwd, "--operation", "handoff", "--json"],
      { cwd, timeout: 5000, allowProvision: false },
    ));
    const validPath = (value) => typeof value === "string" && value.trim().length > 0
      && !/[\x00-\x1f\x7f]/.test(value)
      && (posix.isAbsolute(value) || win32.isAbsolute(value));
    if (policy?.version !== 1 || policy.allowed !== true
        || !validPath(policy.repository)
        || ![null, true].includes(policy.expose_agent)
        || !Array.isArray(policy.sources) || !Array.isArray(policy.denied_by)
        || !policy.sources.every(validPath) || policy.denied_by.length !== 0
        || Object.hasOwn(policy, "error") || Object.hasOwn(policy, "code")) {
      throw new Error("Required repository hosting receiver returned invalid policy.");
    }
    return { ok: true, policy };
  } catch (error) {
    return {
      ok: false,
      reason: "repository-hosting-refused",
      error: describeCliError(error)
        || "Repository hosting check failed; use an eligible external harness.",
    };
  }
}


// --- Diagnostic helpers (CLI-only surface: list-sessions, get-previous-session,
// abort) -- these back the payload-local `context-handoff` command's own
// subcommands of the same name, so both the extension (where applicable) and
// the CLI-only fallback read the exact same worktree/session lineage
// agent-worktrees itself tracks, rather than re-deriving it from timestamps
// or brief content. `listWorktreeSessions`/`getPreviousSession` degrade to an
// explicit `available: false` result (never a guess) when agent-worktrees is
// not installed. `abort` is different: it depends on agent-dispatch for a
// task-backed handoff, but a file-backed handoff needs neither -- its
// failures report `{ ok: false, ... }` with a message/error, not
// `available: false`.

// List every session agent-worktrees has recorded for a worktree, plus the
// handoff chain linking them -- the same facts `agent-worktrees list-sessions
// --worktree <id> --json` returns, wrapped so a caller need not know that
// exact invocation. `worktreeId` defaults to the one bound to `cwd`; when
// omitted, `sessionId` (if known) is passed to `agentWorktreesGet`'s own
// binding-first resolution so a caller sitting in a project anchor or any
// other cwd that isn't literally the session's worktree can still resolve
// it, rather than reporting unavailable just because cwd inference missed.
export function listWorktreeSessions(cwd, worktreeId = null, sessionId = null, execute = runCli) {
  const resolvedWorktree = worktreeId || agentWorktreesGet("worktree-id", cwd, sessionId, execute);
  if (!resolvedWorktree) {
    return {
      available: false,
      reason: "no worktree id was resolvable from cwd or the given session id, and none was passed explicitly",
    };
  }
  try {
    const raw = execute(
      "agent-worktrees", // marketplace-isolation: allow diagnostic-tooling
      ["list-sessions", "--worktree", resolvedWorktree, "--all-projects", "--json"],
      { cwd, timeout: 15000 },
    );
    const parsed = JSON.parse(raw);
    return { available: true, worktree: resolvedWorktree, ...parsed };
  } catch (error) {
    return {
      available: false,
      worktree: resolvedWorktree,
      reason: describeCliError(error) || "agent-worktrees list-sessions failed",
    };
  }
}

// Resolve the immediate predecessor of a given session within its worktree's
// own recorded handoff chain (the `successor === sessionId` entry's
// `predecessor`) -- the exact fact `formatConsumeResult`/`buildResumePrompt`
// now surface automatically at consume time, exposed here as a standalone
// lookup for a session that already knows its own id but wants to confirm or
// re-derive its predecessor later (e.g. after a restart, or from a sibling
// tool). Never guesses past agent-worktrees' own recorded chain.
export function getPreviousSession(cwd, sessionId, worktreeId = null, execute = runCli) {
  if (!sessionId) {
    return { available: false, reason: "a session id is required" };
  }
  const sessions = listWorktreeSessions(cwd, worktreeId, sessionId, execute);
  if (!sessions.available) return sessions;
  const knownSessions = Array.isArray(sessions.sessions) ? sessions.sessions : [];
  if (!knownSessions.some((entry) => entry?.id === sessionId)) {
    // A mistyped id or a mismatched explicit --worktree must never be
    // conflated with a genuinely-first session -- that would be a false
    // diagnostic (PR #4570 review round 14): report unavailable instead of
    // silently falling through to the "no recorded handoff" branch below.
    return {
      available: false,
      worktree: sessions.worktree,
      reason: `session '${sessionId}' is not recorded on worktree '${sessions.worktree}'`,
    };
  }
  const handoffs = Array.isArray(sessions.handoffs) ? sessions.handoffs : [];
  const link = handoffs.find((entry) => entry?.successor === sessionId);
  if (!link) {
    return {
      available: true,
      worktree: sessions.worktree,
      sessionId,
      predecessorSession: null,
      reason: "no recorded handoff names this session as a successor "
        + "(it may be the worktree's first session, or predate lineage tracking)",
    };
  }
  return {
    available: true,
    worktree: sessions.worktree,
    sessionId,
    predecessorSession: link.predecessor || null,
    handoff: link,
  };
}

// Cancel a pending handoff before it is ever consumed -- distinct from
// consuming it (which claims and hands off responsibility) and distinct from
// `abandonSupersededHandoffs` (which is an internal, automatic supersession
// side effect of storing a NEW handoff). This is an explicit, operator/agent
// -directed "never mind" for one named handoff. A task-backed handoff is
// abandoned via the same agent-dispatch primitive `abandonSupersededHandoffs`
// already uses; a file-backed handoff is marked consumed with an explicit
// `aborted: true` marker so it is never offered again, without pretending a
// real successor claimed it (`consumedBySession` stays null).
//
// `taskId` is caller-supplied (a typo'd or copied id is a realistic input),
// so this never abandons blind: it fetches the task first and requires the
// SAME ownership predicate `handoff_claim_release.py`'s own
// `_is_handoff_task` already uses server-side (`"handoff" in labels` OR
// `source == "context-handoff"`). Only `proposed`/`queued` -- genuinely
// unconsumed -- are eligible for THIS command; `claimed`/`started`/
// `suspended` mean a successor already consumed it and may be actively
// working, which "cancel before consumption" must never touch (a deferred
// `agent-dispatch consume --defer-complete` leaves the task `started`, not
// terminal). The `show` read and the `abandon` write are two separate calls,
// so a consumption can still land in between -- `--expected-status` passes
// the status just observed through to the server's own atomic check, so a
// racing consumption is rejected there rather than trusted to this
// process's own stale read.
export { knownHandoffSearchRoots, discoverFileHandoffPath };
