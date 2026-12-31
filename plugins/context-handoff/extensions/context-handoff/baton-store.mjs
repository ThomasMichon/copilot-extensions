// Durable handoff baton codecs, file-backed store, agent-dispatch task store,
// session-state markers, and delivery checkpoints.
import {
  closeSync, existsSync, mkdirSync, openSync, readdirSync, readFileSync,
  renameSync, statSync, unlinkSync, writeFileSync,
} from "node:fs";
import { basename, dirname, join } from "node:path";
import { createHash } from "node:crypto";
import { buildCutoverSeed, leadFrom } from "./cutover-seed.mjs";
import { supersededHandoffIds } from "./handoff-tasks.mjs";
import { captureHandoffIdentity } from "./handoff-identity.mjs";
import { cliJson, copilotHome, describeCliError, isProcessAlive, runCli } from "./cli-runner.mjs";
import {
  agentDispatchAvailable,
  agentWorktreesGet,
  agentWorktreesGetResult,
  discoverFileHandoffPath,
  handoffDirFor,
  knownHandoffSearchRoots,
  normalizeHandoffTitle,
  safePathSegment,
  sessionBindingForSession,
  worktreeInfo,
} from "./worktree-queries.mjs";

export const HANDOFF_META_PREFIX = "<!-- context-handoff:";
export const HANDOFF_META_SUFFIX = "-->";
export const ABORT_ELIGIBLE_TASK_STATUSES = new Set(["proposed", "queued"]);

export function makeHandoffMetadata(
  { sid, cwd, title, storage, taskId = null },
  get = agentWorktreesGet,
) {
  const { wtDir, worktree, stateDir } = worktreeInfo(cwd, sid, get);
  const id = `handoff-${safePathSegment(sid)}`;
  return {
    kind: "context-handoff",
    version: 2,
    id,
    storage,
    taskId,
    sessionId: sid,
    cwd,
    title: title || "",
    worktree,
    worktreeDir: wtDir,
    stateDir,
    authorIdentity: captureHandoffIdentity(sid, worktree),
    createdAt: new Date().toISOString(),
  };
}

export function encodeHandoffPayload(promptText, metadata) {
  return `${HANDOFF_META_PREFIX} ${JSON.stringify(metadata)} ${HANDOFF_META_SUFFIX}\n${promptText}`;
}

export function decodeHandoffPayload(raw) {
  const text = String(raw || "");
  const firstNewline = text.indexOf("\n");
  const firstLine = (
    firstNewline >= 0 ? text.slice(0, firstNewline) : text
  ).replace(/\r$/, "");
  if (!firstLine.startsWith(HANDOFF_META_PREFIX) || !firstLine.endsWith(HANDOFF_META_SUFFIX)) {
    return { metadata: null, text };
  }
  const jsonText = firstLine
    .slice(HANDOFF_META_PREFIX.length, -HANDOFF_META_SUFFIX.length)
    .trim();
  try {
    return {
      metadata: JSON.parse(jsonText),
      text: firstNewline >= 0 ? text.slice(firstNewline + 1) : "",
    };
  } catch {
    return { metadata: null, text };
  }
}


export function writeJsonAtomic(path, value) {
  const tmp = `${path}.${process.pid}.tmp`;
  try {
    writeFileSync(tmp, JSON.stringify(value, null, 2), "utf-8");
    renameSync(tmp, path);
  } finally {
    try { unlinkSync(tmp); } catch { /* renamed or never created */ }
  }
}

// --- file-backed store ----------------------------------------------------
export function saveFileHandoff(promptText, sid, cwd, title) {
  const metadata = makeHandoffMetadata({ sid, cwd, title, storage: "file" });
  const dir = metadata.stateDir ? join(metadata.stateDir, "handoff") : null;
  if (!dir) {
    const resolution = agentWorktreesGetResult(
      "worktree-state-dir", cwd, sid,
    );
    return {
      error:
        `${resolution.error}. Run \`agent-worktrees get worktree-state-dir ` +
        `${sid ? `--session-id ${safePathSegment(sid)}` : ""}\` from the ` +
        "intended adopted checkout and verify it reports a machine-local path.",
    };
  }
  const path = join(dir, `${metadata.id}.json`);
  try {
    mkdirSync(dir, { recursive: true });
    writeJsonAtomic(path, {
        ...metadata, consumed: false, consumedAt: null, promptText,
    });
    return { path, id: metadata.id, metadata };
  } catch (error) {
    return {
        error:
          `resolved handoff state directory ${dir}, but the atomic write failed: ` +
          `${error?.message || String(error)}`,
    };
  }
}

export function readFileHandoff(
  cwd,
  sid,
  handoffId,
  explicitPath = null,
  { get = agentWorktreesGet, execute = runCli } = {},
) {
  const filename = `${safePathSegment(handoffId)}.json`;
  let path = explicitPath || (() => {
    const dir = handoffDirFor(cwd, sid, get);
    return dir ? join(dir, filename) : null;
  })();
  if ((!path || !existsSync(path)) && !explicitPath) {
    // A recovery locator must remain usable from a bare/HOME resume or any
    // other cwd that is outside the adopted project that stored the handoff.
    path = discoverFileHandoffPath(cwd, handoffId, execute) || path;
  }
  if (!path || !existsSync(path)) return null;
  try {
    return { path, record: JSON.parse(readFileSync(path, "utf-8")) };
  } catch {
    return null;
  }
}

export function markFileHandoffConsumed(path, record, sid) {
  const consumed = {
    ...record,
    consumed: true,
    consumedAt: record.consumedAt || new Date().toISOString(),
    consumedBySession: sid || record.consumedBySession || null,
    ...(!record.consumed ? {
      consumerIdentity: captureHandoffIdentity(sid, record.worktree),
    } : {}),
  };
  writeJsonAtomic(path, consumed);
  return consumed;
}

// Shared lock-acquire-with-stale-reclaim for `<handoff>.json.consume.lock`,
// used by BOTH `consumeFileHandoffOnce` and `abortFileHandoff` so an abort
// racing a real consume (or vice versa) is refused rather than silently
// racing an atomic write -- and so a lock abandoned by a crashed holder
// doesn't permanently block either operation. Returns `{ ok: true, lockFd }`
// on success (caller owns closing/unlinking the lock when done) or
// `{ ok: false, busy, claimedBySession, message }` on failure.
function acquireFileHandoffLockWithReclaim(lockPath, sid, describeTarget) {
  let lockFd = null;
  for (let attempt = 0; attempt < 2 && lockFd === null; attempt++) {
    try {
      lockFd = openSync(lockPath, "wx");
      writeFileSync(lockFd, JSON.stringify({
        pid: process.pid, sessionId: sid || null, createdAt: new Date().toISOString(),
      }), "utf-8");
    } catch (error) {
      if (error?.code !== "EEXIST") {
        if (lockFd !== null) {
          try { closeSync(lockFd); } catch { /* best-effort */ }
          lockFd = null;
        }
        try { unlinkSync(lockPath); } catch { /* nothing to clean */ }
        return {
          ok: false,
          message: `Could not lock ${describeTarget()}: ${error.message}`,
        };
      }
      let ownerPid = null;
      let ownerSessionId = null;
      let lockAgeMs = 0;
      try {
        const lockInfo = JSON.parse(readFileSync(lockPath, "utf-8"));
        ownerPid = lockInfo.pid;
        ownerSessionId = lockInfo.sessionId || null;
      } catch { /* incomplete lock from a crashed writer */ }
      try {
        lockAgeMs = Date.now() - statSync(lockPath).mtimeMs;
      } catch { /* lock vanished or cannot be inspected */ }
      let ownerAlive = false;
      if (Number.isInteger(ownerPid) && ownerPid > 0) {
        ownerAlive = isProcessAlive(ownerPid);
      }
      const safeToReclaim = Number.isInteger(ownerPid)
        ? !ownerAlive
        : lockAgeMs >= 30_000;
      if (safeToReclaim && attempt === 0) {
        const recoveryPath = `${lockPath}.recover`;
        let recoveryFd = null;
        for (let recoveryAttempt = 0; recoveryAttempt < 2 && recoveryFd === null; recoveryAttempt++) {
          try {
            recoveryFd = openSync(recoveryPath, "wx");
            writeFileSync(recoveryFd, JSON.stringify({
              pid: process.pid, createdAt: new Date().toISOString(),
            }), "utf-8");
          } catch (recoveryError) {
            if (recoveryError?.code !== "EEXIST") break;
            let recoveryPid = null;
            let recoveryAgeMs = 0;
            try {
              recoveryPid = JSON.parse(readFileSync(recoveryPath, "utf-8")).pid;
            } catch { /* incomplete recovery lock */ }
            try {
              recoveryAgeMs = Date.now() - statSync(recoveryPath).mtimeMs;
            } catch { /* vanished */ }
            let recoveryAlive = false;
            if (Number.isInteger(recoveryPid) && recoveryPid > 0) {
              recoveryAlive = isProcessAlive(recoveryPid);
            }
            const recoveryStale = Number.isInteger(recoveryPid)
              ? !recoveryAlive
              : recoveryAgeMs >= 30_000;
            if (recoveryStale && recoveryAttempt === 0) {
              try { unlinkSync(recoveryPath); } catch { /* raced another recovery */ }
              continue;
            }
            break;
          }
        }
        if (recoveryFd === null) {
          return {
            ok: false,
            busy: true,
            message: `${describeTarget()} recovery is already active.`,
          };
        }
        try {
          let currentPid = null;
          let currentAgeMs = 0;
          try {
            currentPid = JSON.parse(readFileSync(lockPath, "utf-8")).pid;
          } catch { /* incomplete lock */ }
          try {
            currentAgeMs = Date.now() - statSync(lockPath).mtimeMs;
          } catch { /* already gone */ }
          let currentAlive = false;
          if (Number.isInteger(currentPid) && currentPid > 0) {
            currentAlive = isProcessAlive(currentPid);
          }
          const stillStale = Number.isInteger(currentPid)
            ? !currentAlive
            : currentAgeMs >= 30_000;
          if (stillStale) {
            try { unlinkSync(lockPath); } catch { /* already gone */ }
          }
        } finally {
          try { closeSync(recoveryFd); } catch { /* best-effort */ }
          try { unlinkSync(recoveryPath); } catch { /* already gone */ }
        }
        continue;
      }
      return {
        ok: false,
        busy: true,
        claimedBySession: ownerSessionId,
        message:
          `${describeTarget()} is already locked ` +
          `by session \`${ownerSessionId || "unknown"}\` (an active consume or ` +
          "abort is in progress). Retry only once that finishes.",
      };
    }
  }
  return { ok: true, lockFd };
}

export function consumeFileHandoffOnce(
  cwd, sid, handoffId, explicitPath = null,
  options = {},
) {
  const found = readFileHandoff(cwd, sid, handoffId, explicitPath, options);
  if (!found) {
    return { ok: false, message: "File-backed handoff was not found." };
  }
  const lockPath = `${found.path}.consume.lock`;
  const acquired = acquireFileHandoffLockWithReclaim(
    lockPath, sid, () => `handoff ${found.record.id || found.path}`,
  );
  if (!acquired.ok) return acquired;
  const lockFd = acquired.lockFd;
  try {
    const current = readFileHandoff(
      cwd, sid, handoffId, found.path, options,
    );
    if (!current) {
      return { ok: false, message: "File-backed handoff disappeared before consumption." };
    }
    if (current.record.consumed) {
      if (sid && current.record.consumedBySession === sid) {
        return {
          ok: true,
          resumedDelivery: true,
          path: current.path,
          record: current.record,
        };
      }
      return {
        ok: false,
        alreadyConsumed: true,
        id: current.record.id,
        claimedBySession: current.record.consumedBySession || null,
        message:
          `Handoff ${current.record.id || current.path} was already consumed by ` +
          `session \`${current.record.consumedBySession || "unknown"}\` at ` +
          `${current.record.consumedAt || "an unknown time"}. Do not replay it.`,
      };
    }
    const record = markFileHandoffConsumed(
      current.path, current.record, sid,
    );
    return { ok: true, path: current.path, record };
  } finally {
    if (lockFd !== null) {
      try { closeSync(lockFd); } catch { /* best-effort */ }
    }
    try { unlinkSync(lockPath); } catch { /* already gone */ }
  }
}

// --- agent-dispatch task store --------------------------------------------
export function agentDispatchJson(argv, cwd, execute = runCli) {
  try {
    return JSON.parse(execute("agent-dispatch", argv, { cwd, timeout: 15000 })); // marketplace-isolation: allow agent-dispatch-management
  } catch {
    return null;
  }
}

export function abandonSupersededHandoffs(cwd, worktree, keepId, execute = runCli) {
  const tasks = agentDispatchJson(
    ["list", "--status", "proposed,queued", "--label", "handoff"], cwd, execute,
  );
  for (const id of supersededHandoffIds(tasks, worktree, keepId)) {
    try {
      execute("agent-dispatch", // marketplace-isolation: allow agent-dispatch-management
        ["abandon", id, "--permit", "--reason", "superseded by a newer handoff for this worktree"],
        { cwd, timeout: 15000 });
    } catch { /* best-effort -- GC orphan pass is the backstop */ }
  }
}

export function findHandoffTask(cwd, worktree) {
  const tasks = agentDispatchJson(
    ["list", "--status", "proposed,queued", "--label", "handoff"], cwd,
  );
  if (!Array.isArray(tasks)) return null;
  const mine = tasks.filter((task) => task?.target_worktree === worktree);
  mine.sort((a, b) => (a.created_at < b.created_at ? 1 : -1));
  return mine[0] || null;
}

export function readTaskPayloadRaw(cwd, taskId, execute = runCli) {
  try {
    return execute( // marketplace-isolation: allow agent-dispatch-management
      "agent-dispatch", ["payload", taskId, "--raw"],
      { cwd, timeout: 15000 },
    );
  } catch {
    return "";
  }
}

export function runAgentDispatchConsume(cwd, taskId, deferComplete) {
  const argv = ["consume", taskId];
  if (deferComplete) argv.push("--defer-complete");
  return runCli("agent-dispatch", argv, { cwd, timeout: 20000 }); // marketplace-isolation: allow agent-dispatch-management
}

// A handoff task means "resume THIS worktree's work" -- until it is consumed
// or abandoned, the worktree it targets must not be finalized out from under
// it (the exact "forgotten handoff" failure mode this closes). Journals a
// `task`-kind agent-worktrees claim on `worktree` (the same one the task
// targets, since dispatchHandoff always runs from within it -- passed
// explicitly via `--worktree` rather than left to cwd inference, so this
// stays correct even if a future caller's cwd ever diverges) via the same
// `claims add task <id>` primitive agent-dispatch's own
// `hibernation_claims.add_hibernation_claim` uses for its own, unrelated
// hibernation use case. This is deliberately a bookkeeping claim on the
// WORKTREE's own resource ledger, NOT the task being claimed/self-assigned in
// agent-dispatch's own sense -- the task stays `proposed`/unclaimed, free for
// its intended successor to `consume` normally; only agent-worktrees'
// finalize obligation-settlement gate (kind-agnostic; any unsettled claim
// blocks) sees this. Best-effort and non-fatal: a worktree that cannot
// journal the claim should still get its handoff task, since the claim is
// defense in depth, not a precondition. The matching release lives
// server-side in agent-dispatch (`handoff_claim_release.py`), hooked into the
// coordinator's own complete/abandon entry points (shared by the CLI, MCP,
// and any direct HTTP caller) rather than any one transport, and targets the
// claim explicitly by the task's own `target_worktree` field -- so it fires
// regardless of which process or cwd resolves the handoff.
export function addHandoffClaim(cwd, taskId, worktree, execute = runCli) {
  try {
    const result = JSON.parse(execute(
      "agent-worktrees",
      [
        "claims", "add", "task", taskId, "--note", "context handoff",
        "--worktree", worktree, "--json",
      ],
      { cwd, timeout: 15000 },
    ));
    return result?.claim_binding?.contract === "context-handoff-creator-claim/v1"
      ? result.claim_binding : null;
  } catch { /* best-effort -- defense in depth, not a precondition */ }
  return null;
}

// PR #3248 review (comment 9): `dispatchHandoff` publishes the task (making
// it immediately claimable) BEFORE `addHandoffClaim` journals its worktree
// claim -- a fast successor can claim/complete/abandon it in that gap, so
// the terminal-transition release hook (`handoff_claim_release.py`, server-
// side in agent-dispatch) fires while no claim exists yet, then
// `addHandoffClaim` creates one moments later for a task that is ALREADY
// terminal. No further transition will ever happen to re-trigger that
// release hook, so the claim sits there forever, blocking finalize. True
// atomicity isn't available (task creation and claim journaling are two
// separate CLI processes against two separate stores), so the practical
// fix is this narrow post-claim reconciliation: immediately after
// journaling, re-read the task's fresh status and release the claim inline
// if it's already terminal -- closing the gap without needing the
// asynchronous hook to have won the race.
const HANDOFF_TERMINAL_STATUSES = new Set(["completed", "abandoned", "dead_letter"]);

export function reconcileHandoffCreatorClaim(cwd, taskId, task, execute = runCli) {
  if (task?.handoff_claim_contract !== "context-handoff-creator-claim/v1") {
    return { claimSettled: false, claimNote: "The task owner does not support exact creator-claim reconciliation." };
  }
  try {
    const result = cliJson(
      "agent-dispatch", ["handoff-claim", taskId], cwd, 45000, execute,
    );
    if (result?.id !== taskId || result.claimSettled !== true || result.taskTerminal !== true) {
      return {
        claimSettled: false,
        claimNote: result?.claimNote || "The task owner did not confirm exact creator settlement.",
      };
    }
    return { claimSettled: true };
  } catch (error) {
    return { claimSettled: false, claimNote: describeCliError(error) || "Creator settlement is pending." };
  }
}

export function releaseHandoffClaimIfTerminal(cwd, taskId, worktree, execute = runCli) {
  try {
    const fresh = cliJson("agent-dispatch", ["show", taskId], cwd, 15000, execute);
    if (!fresh || !HANDOFF_TERMINAL_STATUSES.has(fresh.status)) return;
    return reconcileHandoffCreatorClaim(cwd, taskId, fresh, execute);
  } catch { /* best-effort -- the async server-side hook already tried and
               lost this exact race; an operator can still release by hand */ }
}

// Exported for testability (pure function, no I/O): the dedup key folds in a
// short content hash rather than just the session id. agent-dispatch's
// `create` is idempotent per dedup-key -- a repeat call with the SAME key
// returns the existing nonterminal task unchanged, even with different
// --payload-file content. Without the hash, a deliberate re-save after this
// session's own worktree sync (guidance tells the agent to always re-save
// post-sync) would silently keep the stale pre-sync payload live. Identical
// content still maps to the same key, so a true accidental duplicate call
// still dedupes as before; only genuinely different content earns a fresh
// task, and `abandonSupersededHandoffs` retires whatever it superseded.
export function handoffDedupKey(sid, promptText) {
  const contentHash = createHash("sha256").update(promptText).digest("hex").slice(0, 12);
  return `handoff-${sid}-${contentHash}`;
}

export function dispatchHandoff(
  promptText, sid, cwd, title,
  { get = agentWorktreesGet, execute = runCli } = {},
) {
  const metadata = makeHandoffMetadata({ sid, cwd, title, storage: "agent-dispatch" }, get);
  const dir = metadata.stateDir ? join(metadata.stateDir, "handoff") : null;
  if (!dir) return null;
  const tmp = join(dir, `${metadata.id}-payload-${process.pid}.md`);
  const claimTmp = join(dir, `${metadata.id}-claim-${process.pid}.json`);
  try {
    const peer = cliJson("agent-dispatch", ["health"], cwd, 15000, execute);
    if (peer?.handoff_claim_contract !== "context-handoff-creator-claim/v1") return null;
    mkdirSync(dir, { recursive: true });
    writeFileSync(tmp, encodeHandoffPayload(promptText, metadata), "utf-8");
    const machine = get("machine", cwd, sid);
    const wtDir = get("worktree-dir", cwd, sid);
    const worktree = wtDir ? basename(wtDir) : null;
    // A handoff must land in its OWN worktree; without one, bail to the file
    // flow rather than file an unpinned, anyone-can-claim task.
    if (!worktree) return null;
    const argv = [
      "create", title || "Handoff: continue this session",
      "--proposed", "--label", "handoff", "--source", "context-handoff",
      "--dedup-key", handoffDedupKey(sid, promptText), "--payload-file", tmp,
      "--target-worktree", worktree, "--affinity", `worktree=${worktree}`,
    ];
    if (machine) argv.push("--target-machine", machine);
    const task = JSON.parse(execute("agent-dispatch", argv, { cwd, timeout: 15000 })); // marketplace-isolation: allow agent-dispatch-management
    if (task?.id) {
      let binding = task.handoff_claim || addHandoffClaim(cwd, task.id, worktree, execute);
      if (binding && !task.handoff_claim) {
        try {
          writeFileSync(claimTmp, JSON.stringify(binding), "utf-8");
          const recorded = cliJson(
            "agent-dispatch", ["handoff-claim", task.id, "--binding-file", claimTmp],
            cwd, 45000, execute,
          );
          binding = recorded?.claimBinding || null;
        } catch { binding = null; }
      }
      metadata.creatorClaim = binding;
      metadata.creatorClaimPending = !binding;
      // #3248 review comment 9: the task was already publicly claimable
      // above, before this claim existed -- close that race's window right
      // here rather than trusting only the async server-side hook, which
      // may already have lost it.
      releaseHandoffClaimIfTerminal(cwd, task.id, worktree, execute);
      abandonSupersededHandoffs(cwd, worktree, task.id, execute);
    }
    if (!task?.id) return null;
    const retained = decodeHandoffPayload(
      typeof task.payload_inline === "string"
        ? task.payload_inline : readTaskPayloadRaw(cwd, task.id, execute),
    ).metadata;
    return {
      id: task.id,
      metadata: {
        ...(retained || { ...metadata, authorIdentity: null }), taskId: task.id,
        creatorClaim: task.handoff_claim || metadata.creatorClaim || null,
        creatorClaimPending: !(task.handoff_claim || metadata.creatorClaim),
      },
    };
  } catch {
    return null;
  } finally {
    try { unlinkSync(tmp); } catch { /* already gone */ }
    try { unlinkSync(claimTmp); } catch { /* already gone */ }
  }
}


function sessionStateDirFor(sessionId) {
  const safe = safePathSegment(sessionId);
  return join(copilotHome(), "session-state", safe);
}

export function sessionStateHandoffPath(sessionId) {
  return join(sessionStateDirFor(sessionId), "handoff-request.json");
}

export function readSessionStateHandoff(sessionId) {
  const path = sessionStateHandoffPath(sessionId);
  if (!existsSync(path)) return null;
  try {
    return { path, record: JSON.parse(readFileSync(path, "utf-8")) };
  } catch {
    return null;
  }
}

export function writeSessionStateHandoff(
  { sid, promptText, stored, seed },
) {
  if (!sid) return { ok: false, path: null, error: "session id is unavailable" };
  const path = sessionStateHandoffPath(sid);
  const record = {
    kind: "context-handoff-session-request",
    version: 1,
    sessionId: sid,
    storage: stored.storage,
    handoffId: stored.id,
    taskId: stored.taskId || null,
    handoffPath: stored.path || null,
    worktree: stored.metadata?.worktree || null,
    worktreeDir: stored.metadata?.worktreeDir || null,
    stateDir: stored.metadata?.stateDir || null,
    authorIdentity: stored.metadata?.authorIdentity || null,
    creatorClaim: stored.metadata?.creatorClaim || null,
    title: stored.metadata?.title || "",
    seed,
    promptText,
    consumed: false,
    consumedAt: null,
    consumedBySession: null,
    createdAt: new Date().toISOString(),
  };
  try {
    mkdirSync(dirname(path), { recursive: true });
    writeJsonAtomic(path, record);
    return { ok: true, path, record };
  } catch (error) {
    return {
      ok: false,
      path,
      error:
        `resolved session-state directory ${dirname(path)}, but the handoff ` +
        `request write failed: ${error?.message || String(error)}`,
    };
  }
}

export function markSessionStateHandoffConsumed(
  predecessorSessionId,
  {
    consumedBySession = null, handoffId = null, aborted = false, abortReason = null,
    consumerIdentity = null,
  } = {},
) {
  if (!predecessorSessionId) return null;
  const found = readSessionStateHandoff(predecessorSessionId);
  if (!found?.record) return null;
  const current = found.record;
  if (handoffId && current.handoffId && current.handoffId !== handoffId) {
    return current;
  }
  const consumed = {
    ...current,
    consumed: true,
    consumedAt: current.consumedAt || new Date().toISOString(),
    consumedBySession: consumedBySession || current.consumedBySession || null,
    ...(!current.consumed && !aborted ? { consumerIdentity } : {}),
    ...(aborted ? { aborted: true, abortReason: abortReason || current.abortReason || null } : {}),
  };
  writeJsonAtomic(found.path, consumed);
  return consumed;
}

function deliveryCheckpointPath(metadata, token) {
  const stateDir = metadata?.stateDir;
  if (!stateDir || !token) return null;
  return join(
    stateDir,
    "handoff",
    `delivery-${safePathSegment(token)}.json`,
  );
}

function readDeliveryCheckpoint(path) {
  if (!path || !existsSync(path)) return null;
  try {
    return JSON.parse(readFileSync(path, "utf-8"));
  } catch {
    return null;
  }
}

function writeDeliveryCheckpoint(checkpoint) {
  if (!checkpoint?.path) return checkpoint;
  mkdirSync(dirname(checkpoint.path), { recursive: true });
  checkpoint.updatedAt = new Date().toISOString();
  writeJsonAtomic(checkpoint.path, checkpoint);
  return checkpoint;
}

function checkpointStep(checkpoint, name, detail = null) {
  if (!checkpoint) return;
  checkpoint.steps = checkpoint.steps || {};
  checkpoint.steps[name] = true;
  checkpoint.stepTimes = checkpoint.stepTimes || {};
  checkpoint.stepTimes[name] = new Date().toISOString();
  if (detail !== null) {
    checkpoint.details = checkpoint.details || {};
    checkpoint.details[name] = detail;
  }
  writeDeliveryCheckpoint(checkpoint);
}

function prepareTaskDeliveryCheckpoint(
  cwd, taskId, sid, decoded = null, stateDirResolver = agentWorktreesGet,
) {
  const source = decoded || decodeHandoffPayload(readTaskPayloadRaw(cwd, taskId));
  const metadata = source.metadata || {};
  if (!metadata.stateDir) {
    metadata.stateDir = stateDirResolver(
      "worktree-state-dir", cwd, sid,
    );
  }
  const path = deliveryCheckpointPath(metadata, taskId);
  const existing = readDeliveryCheckpoint(path);
  if (existing) {
    if (existing.consumerSession && existing.consumerSession !== sid) {
      return {
        ok: false,
        claimedBySession: existing.consumerSession,
        worktree: existing.metadata?.worktree || null,
        predecessorSession: existing.predecessorSession || existing.metadata?.sessionId || null,
        message:
          `Handoff ${taskId} is already being delivered to ` +
          `${existing.consumerSession}; refusing replay in ${sid || "unknown"}.`,
      };
    }
    return { ok: true, checkpoint: existing };
  }
  if (!path) {
    return {
      ok: false,
      message: "Task-backed handoff metadata has no durable worktree state path.",
    };
  }
  const checkpoint = {
    kind: "context-handoff-delivery",
    version: 1,
    path,
    handoffToken: taskId,
    predecessorSession: metadata.sessionId || null,
    consumerSession: sid || null,
    metadata,
    payload: source.text || "",
    steps: {
      payloadStored: true,
      consumeAttempted: false,
      taskConsumed: false,
      promptInjected: false,
    },
    createdAt: new Date().toISOString(),
  };
  writeDeliveryCheckpoint(checkpoint);
  return { ok: true, checkpoint };
}

export function findTaskDeliveryCheckpoint(cwd, sid) {
  const root = handoffDirFor(cwd, sid);
  if (!root || !existsSync(root)) return null;
  let newest = null;
  let newestMtime = 0;
  let files;
  try {
    files = readdirSync(root);
  } catch {
    return null;
  }
  for (const file of files) {
    if (!file.startsWith("delivery-") || !file.endsWith(".json")) continue;
    const path = join(root, file);
    try {
      const checkpoint = JSON.parse(readFileSync(path, "utf-8"));
      if (
        checkpoint.kind !== "context-handoff-delivery"
        || checkpoint.consumerSession !== sid
        || checkpoint.steps?.promptInjected
      ) continue;
      const mtime = statSync(path).mtimeMs;
      if (mtime > newestMtime) {
        newestMtime = mtime;
        newest = checkpoint;
      }
    } catch {
      // Ignore malformed or concurrently replaced checkpoints.
    }
  }
  return newest;
}

export function markDeliveryPromptInjected(pathOrCheckpoint) {
  const checkpoint = typeof pathOrCheckpoint === "string"
    ? readDeliveryCheckpoint(pathOrCheckpoint)
    : pathOrCheckpoint;
  if (!checkpoint?.path) return null;
  checkpointStep(checkpoint, "promptInjected");
  return checkpoint;
}

export function findHandoffFile(cwd, sid) {
  const root = handoffDirFor(cwd, sid);
  if (!root || !existsSync(root)) return null;
  let best = null;
  let bestScore = 0;
  let files;
  try {
    files = readdirSync(root);
  } catch {
    return null;
  }

  for (const file of files) {
    if (
      !file.endsWith(".json")
      || file.startsWith("delivery-")
    ) continue;
    const path = join(root, file);
    try {
      const record = JSON.parse(readFileSync(path, "utf-8"));
      if (record.consumed && record.consumedBySession !== sid) continue;
      const score = statSync(path).mtimeMs
        + ((record.cwd === cwd) ? 1e15 : 0);
      if (score > bestScore) {
        bestScore = score;
        best = { path, record };
      }
    } catch {
      // Ignore malformed or concurrently replaced records.
    }
  }
  return best;
}

function loadStoredTaskHandoff(cwd, taskId, execute = runCli) {
  const raw = readTaskPayloadRaw(cwd, taskId, execute);
  const decoded = decodeHandoffPayload(raw);
  if (!decoded.text && !decoded.metadata) return null;
  // Abandoning a task does not make its payload unreadable -- agent-dispatch's
  // payload endpoint resolves payloads without checking task status. Reject
  // an abandoned/terminal task here too (mirroring loadStoredFileHandoff's
  // consumed/aborted check just above), or `trigger --handoff-token
  // <aborted-task>` could recreate an unconsumed session-state request and
  // pending ledger entry for a task abort just retired (PR #4570 review
  // round 14).
  const task = agentDispatchJson(["show", taskId], cwd, execute);
  // Fail closed unless `show` positively confirms the task is still
  // proposed/queued -- a claimed/started/suspended task has already been
  // picked up (dispatchTaskConsumed treats it that way too), and a failed
  // `show` itself must never be read as "safe to recover" (PR #4570 review
  // round 15: rejecting only TERMINAL statuses still let every other
  // nonterminal-but-already-consumed state through).
  if (!ABORT_ELIGIBLE_TASK_STATUSES.has(task?.status)) return null;
  return {
    storage: "agent-dispatch",
    id: taskId,
    taskId,
    metadata: decoded.metadata || null,
    promptText: decoded.text || "",
  };
}

function loadStoredFileHandoff(cwd, sid, handoffId, explicitPath = null, fileOpts = {}) {
  const found = readFileHandoff(cwd, sid, handoffId, explicitPath, fileOpts);
  if (!found?.record) return null;
  // A consumed OR aborted record must never be reused to arm a fresh
  // trigger -- both set `consumed: true` (abort also sets `aborted: true`;
  // see abortFileHandoff/markSessionStateHandoffConsumed). Without this, an
  // explicit `trigger --handoff-token <aborted-id>` would rewrite a fresh
  // unconsumed session request for a token abort was supposed to make
  // permanently non-reusable (PR #4570 review round 13).
  if (found.record.consumed) return null;
  return {
    storage: "file",
    id: found.record.id,
    path: found.path,
    metadata: found.record,
    promptText: String(found.record.promptText || ""),
  };
}

// `explicitFilePath`/`fileOpts` exist purely as a testability seam for the
// file-backed lookup (readFileHandoff's own `explicitPath`/`{ get, execute }`
// options) -- production callers never pass them; discovery still runs
// exactly as before.
export function recoverStoredHandoff(
  cwd, sid, handoffToken = null, explicitFilePath = null, fileOpts = {}, execute = runCli,
) {
  const explicitKinds = handoffToken && handoffToken.startsWith("handoff-")
    ? ["file", "agent-dispatch"]
    : ["agent-dispatch", "file"];

  if (handoffToken) {
    for (const kind of explicitKinds) {
      const loaded = kind === "agent-dispatch"
        ? loadStoredTaskHandoff(cwd, handoffToken, execute)
        : loadStoredFileHandoff(cwd, sid, handoffToken, explicitFilePath, fileOpts);
      if (loaded) return loaded;
    }
    return null;
  }

  const { wtDir, worktree } = worktreeInfo(cwd, sid);
  if (worktree) {
    const task = findHandoffTask(cwd, worktree);
    if (task?.id) {
      const loaded = loadStoredTaskHandoff(cwd, task.id, execute);
      if (loaded) {
        loaded.metadata = loaded.metadata || {
          title: task.title || task.name || "",
          worktree,
          worktreeDir: wtDir,
          sessionId: sid,
        };
        return loaded;
      }
    }
  }
  const file = findHandoffFile(cwd, sid);
  if (!file?.record?.id) return null;
  return {
    storage: "file",
    id: file.record.id,
    path: file.path,
    metadata: file.record,
    promptText: String(file.record.promptText || ""),
  };
}


export function storeHandoff({ promptText, sid, cwd, title, preferTask = true }) {
  // Deliberately does NOT touch the worktree's own record: `storeHandoff`
  // backs BOTH `save_handoff_prompt` (documented as the "safe,
  // non-committal" step that must never arm pickup) and `trigger_handoff`
  // (the "arm pickup" step). Recording a handoff there creates a
  // `pending_handoffs` entry agent-worktrees' resident monitor can
  // discover and claim on its own (Copilot review finding on PR #3041:
  // this used to run unconditionally here, so even `save_handoff_prompt`
  // could get auto-launched by the monitor through this exact path). Only
  // `triggerHandoff()` records it now, always with an explicit
  // `live_cutover` flag: the entry itself is recorded for BOTH manual and
  // auto mode (mode governs live-cutover arming, not whether handoff state
  // gets tracked at all), but the monitor's own spawn-eligibility gate
  // requires `live_cutover: true`, which is only ever passed when `mode:
  // auto` (or an explicit `force`) is in effect.
  if (preferTask && agentDispatchAvailable()) {
    const task = dispatchHandoff(promptText, sid, cwd, title);
    if (task) {
      return {
        storage: "agent-dispatch",
        id: task.id,
        taskId: task.id,
        metadata: task.metadata,
      };
    }
  }
  const file = saveFileHandoff(promptText, sid, cwd, title);
  if (!file?.path) {
    return {
      storage: null,
      id: null,
      metadata: null,
      error: file?.error || "unknown file-store failure",
    };
  }
  return { storage: "file", id: file.id, path: file.path, metadata: file.metadata };
}

// Compose the same short locator seed for manual recovery and external pickup.
export function buildSeedForStored(stored) {
  const md = stored.metadata || {};
  const kind = stored.storage === "agent-dispatch" ? "task" : "file";
  const lead = leadFrom(md.title);
  return buildCutoverSeed(kind, stored.id, lead);
}


export {
  acquireFileHandoffLockWithReclaim,
  checkpointStep,
  prepareTaskDeliveryCheckpoint,
  sessionStateDirFor,
};
