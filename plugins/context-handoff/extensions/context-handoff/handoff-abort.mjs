// Explicit cancellation (abort) of pending task-backed and file-backed handoffs.
import { closeSync, unlinkSync } from "node:fs";
import { cliJson, describeCliError, runCli } from "./cli-runner.mjs";
import { agentWorktreesGet } from "./worktree-queries.mjs";
import {
  acquireFileHandoffLockWithReclaim,
  decodeHandoffPayload,
  markSessionStateHandoffConsumed,
  readFileHandoff,
  readTaskPayloadRaw,
  reconcileHandoffCreatorClaim,
  releaseHandoffClaimIfTerminal,
  writeJsonAtomic,
} from "./baton-store.mjs";

const ABORT_ELIGIBLE_TASK_STATUSES = new Set(["proposed", "queued"]);

function taskHasNoExecution(task) {
  return task?.attempts === 0
    && !task.owner && !task.owner_session_id && task.started_at == null && task.claimed_at == null;
}

function unconsumedAbandonedTask(task, taskId) {
  return task?.id === taskId && task.status === "abandoned" && taskHasNoExecution(task);
}

export function abortHandoffTask(cwd, taskId, reason, execute = runCli) {
  let task;
  try {
    task = JSON.parse(execute("agent-dispatch", ["show", taskId], { cwd, timeout: 15000 })); // marketplace-isolation: allow agent-dispatch-management
  } catch (error) {
    return {
      ok: false,
      id: taskId,
      kind: "task",
      error: describeCliError(error) || "agent-dispatch show failed",
    };
  }
  const labels = Array.isArray(task?.labels) ? task.labels : [];
  const isHandoffTask = labels.includes("handoff") || task?.source === "context-handoff";
  if (task?.id !== taskId) {
    return { ok: false, id: taskId, kind: "task", error: "Task owner returned a different task identity." };
  }
  if (!isHandoffTask) {
    return {
      ok: false,
      id: taskId,
      kind: "task",
      error: `Task ${taskId} is not a context-handoff task (no "handoff" label, ` +
        `source is "${task?.source || "unknown"}", not "context-handoff") -- refusing to abandon it.`,
    };
  }
  const retry = unconsumedAbandonedTask(task, taskId);
  if ((!ABORT_ELIGIBLE_TASK_STATUSES.has(task?.status) || !taskHasNoExecution(task)) && !retry) {
    return {
      ok: false,
      id: taskId,
      kind: "task",
      error: `Task ${taskId} is ${task?.status || "in an unknown state"}, not proposed/queued -- ` +
        "either already consumed (a successor may be actively working) or already terminal; refusing to abort.",
    };
  }
  // Decode the payload for its embedded sessionId BEFORE abandoning --
  // abandon may redact/archive the payload once the task goes terminal, so
  // reading it afterward is unreliable and would silently make the
  // session-state-mark and ledger-cancel steps below no-ops in practice
  // (the earlier ordering passed every mocked test yet still had this real
  // gap -- PR #4570 review round 9). This decode is itself best-effort and
  // never fails the abort.
  let predecessorSessionId = null;
  try {
    const decoded = decodeHandoffPayload(readTaskPayloadRaw(cwd, taskId, execute));
    predecessorSessionId = decoded?.metadata?.sessionId || null;
  } catch { /* best-effort */ }
  // Fence the ledger BEFORE the destructive abandon call, not after: a
  // successor can already be associated as the ledger handoff's `candidate`
  // (mid-cutover, per associate_handoff_candidate) while the dispatch task
  // itself is still `proposed`/`queued` -- abandoning the task in that case
  // would destroy the baton an in-flight pickup is actively consuming, even
  // though cancel_handoff itself correctly refuses to touch the ledger
  // entry (PR #4570 review round 17). This is a read-only PEEK
  // (`dryRun: true`): the real cancellation is committed only AFTER abandon
  // itself succeeds below, so a failed abandon (e.g. a race consumer
  // claimed the task in between) never leaves the ledger showing
  // "cancelled" over a task that's still alive (PR #4570 review round 18).
  const creatorClaim = task?.handoff_claim || null;
  if (creatorClaim) {
    const target = task.target_machine;
    const targetMachine = typeof target === "string" ? target.toLowerCase() : null;
    const creatorMachine = typeof creatorClaim.machine === "string" ? creatorClaim.machine.toLowerCase() : null;
    const legacyMachine = creatorClaim.legacy_machine;
    const machineMatches = legacyMachine == null
      ? !target || (targetMachine !== null && targetMachine === creatorMachine)
      : typeof legacyMachine === "string" && targetMachine && creatorMachine
        && legacyMachine.toLowerCase() === targetMachine && targetMachine !== creatorMachine;
    if ((task.target_worktree || task.affinity?.worktree) !== creatorClaim.worktree_id || !machineMatches) {
      return { ok: false, id: taskId, kind: "task", error: "Creator binding contradicts the handoff target." };
    }
  }
  const peek = cancelHandoffInRecord(
    cwd, predecessorSessionId, taskId, execute, { dryRun: true, creatorClaim },
  );
  if (!peek.checked) {
    // Fail CLOSED, not open: a peek failure (worktree id didn't resolve,
    // the CLI call errored, its output didn't parse) is NOT the same as a
    // definitive "no candidate" answer -- proceeding on an unchecked fence
    // could destroy a handoff whose ledger genuinely has an associated
    // successor candidate (PR #4570 review round 19).
    return {
      ok: false,
      id: taskId,
      kind: "task",
      error: `Could not verify whether task ${taskId}'s handoff has an associated successor ` +
        `candidate (${peek.reason || "the ledger fence could not be checked"}) -- refusing to ` +
        "abandon it until the ledger can be inspected.",
    };
  }
  if (peek.raw?.candidate) {
    return {
      ok: false,
      id: taskId,
      kind: "task",
      error: `Task ${taskId}'s handoff already has an associated successor candidate ` +
        `(\`${peek.raw.candidate}\`) mid-pickup -- refusing to abandon it.`,
    };
  }
  try {
    if (!retry) execute(
      "agent-dispatch", // marketplace-isolation: allow agent-dispatch-management
      [
        "abandon", taskId, "--permit", "--reason", reason || "aborted via context-handoff abort",
        "--expected-status", task.status,
      ],
      { cwd, timeout: 15000 },
    );
    const confirmed = cliJson("agent-dispatch", ["show", taskId], cwd, 15000, execute);
    if (!unconsumedAbandonedTask(confirmed, taskId)) {
      return {
        ok: false, id: taskId, kind: "task", taskCancelled: false, claimSettled: false,
        error: "The task owner did not confirm an unconsumed abandonment; creator protection is retained.",
      };
    }
    // Best-effort: mark the predecessor's own session-state handoff-request
    // marker aborted too, so a later `readSessionStateHandoff` lookup (or a
    // stale-claimant check) doesn't keep reporting `consumed: false` for a
    // handoff this command just retired.
    if (predecessorSessionId) {
      try {
        markSessionStateHandoffConsumed(predecessorSessionId, {
          handoffId: taskId, aborted: true, abortReason: reason || null,
        });
      } catch { /* best-effort */ }
    }
    // Commit the real ledger cancellation only now, after the task is
    // confirmed abandoned -- see the peek comment above. A residual race
    // (a candidate associated in the narrow window between the peek and
    // this commit) still isn't fully eliminated; that's the same
    // cross-process gate/lock design tracked by
    // https://github.com/ThomasMichon/copilot-extensions/issues/4619, and
    // this commit call will itself decline to cancel (reporting
    // `cancelled: false`) rather than silently succeeding over it.
    const ledger = cancelHandoffInRecord(
      cwd, predecessorSessionId, taskId, execute, { creatorClaim },
    );
    const creator = ledger.checked && !ledger.raw?.candidate
      ? reconcileHandoffCreatorClaim(cwd, taskId, confirmed, execute)
      : { claimSettled: false, claimNote: "Pending-handoff retirement could not be verified; retry this exact abort." };
    return {
      ok: true,
      id: taskId,
      kind: "task",
      taskCancelled: true,
      ...creator,
      ledgerCancelled: ledger.cancelled,
      ...(ledger.cancelled ? {} : { ledgerNote: ledgerFailureNote(ledger.reason) }),
    };
  } catch (error) {
    return {
      ok: false,
      id: taskId,
      kind: "task",
      taskCancelled: null,
      claimSettled: false,
      error: describeCliError(error) || "agent-dispatch abandon failed",
    };
  }
}

// Retire the agent-worktrees ledger's own `pending_handoffs` entry for this
// EXACT handoff token (the `cancel-handoff` primitive -- distinct from
// agent-worktrees' broad `_cancel_pending_handoffs` sweep, which only fires
// internally as a side effect of a new session registering). Best-effort:
// a failure here never fails the abort itself, since the backing handoff
// record (agent-dispatch task or file) has already been retired by the
// time this runs -- report the outcome honestly instead.
//
// `dryRun: true` peeks at the ledger (candidate/eligibility) WITHOUT
// mutating it -- callers with a separate, harder-to-undo destructive action
// (task abandon / file write) must peek first, perform that action, and
// only commit the real (non-dry-run) cancellation afterward. Committing the
// ledger cancellation before the caller's own destructive action succeeds
// would leave the ledger showing "cancelled" (and possibly the predecessor
// restored to head) even when that action then failed -- e.g. a race
// consumer claimed the task in between, or the file write hit an I/O error
// (PR #4570 review round 18).
//
// `checked` distinguishes "the ledger was genuinely inspected" (true --
// including a definitive "no matching pending entry" answer) from "the
// inspection itself could not be completed" (false -- worktree id didn't
// resolve, the CLI call failed, or its output didn't parse). A DRY-RUN
// caller must fail closed on `checked: false`: collapsing every such
// failure into `raw: null` and treating "not candidate-associated" the same
// as "couldn't tell" would let a transiently unavailable fence (a timeout,
// a version skew before this CLI supported --dry-run, a lock/JSON error)
// silently wave through a handoff whose ledger genuinely has an associated
// successor candidate (PR #4570 review round 19). The COMMIT call (the
// non-dry-run cancellation after the destructive action already succeeded)
// deliberately stays best-effort/fail-open -- there is nothing left to
// protect by then.
export function cancelHandoffInRecord(
  cwd, sessionId, token, execute = runCli, { dryRun = false, creatorClaim = null } = {},
) {
  const qualified = creatorClaim?.contract === "context-handoff-creator-claim/v1"
    && creatorClaim.ref === token && creatorClaim.kind === "task"
    && ["machine", "project", "worktree_id", "creation_nonce", "claim_nonce"]
      .every(key => typeof creatorClaim[key] === "string" && /^[A-Za-z0-9_.:@-]{1,256}$/.test(creatorClaim[key]));
  if (creatorClaim && !qualified) {
    return { cancelled: false, checked: false, reason: "creator claim binding is invalid", raw: null };
  }
  const worktreeId = qualified
    ? creatorClaim.worktree_id : agentWorktreesGet("worktree-id", cwd, sessionId, execute);
  if (!worktreeId) {
    return {
      cancelled: false,
      checked: false,
      reason: "could not resolve a worktree id for this cwd to target the cancellation",
      raw: null,
    };
  }
  try {
    const raw = JSON.parse(
      execute(
        "agent-worktrees", // marketplace-isolation: allow agent-worktrees-management
        [
          "cancel-handoff",
          ...(qualified ? [
            "--owner-ref", `${creatorClaim.machine}/${creatorClaim.project}/${creatorClaim.worktree_id}`,
            "--expected-record-nonce", creatorClaim.creation_nonce,
          ] : ["--worktree-id", worktreeId]),
          "--token", token,
          ...(dryRun ? ["--dry-run"] : []),
        ],
        { cwd, timeout: 5000 },
      ),
    );
    return {
      cancelled: Boolean(raw?.cancelled),
      checked: true,
      reason: raw?.cancelled ? null : (raw?.reason || "token was not a pending ledger entry"),
      raw,
    };
  } catch (error) {
    return {
      cancelled: false,
      checked: false,
      reason: describeCliError(error) || "agent-worktrees cancel-handoff failed",
      raw: null,
    };
  }
}

// Surfaced only when cancelHandoffInRecord's own best-effort call didn't
// report `cancelled: true` -- the backing handoff record is still retired
// either way; this just tells the caller the agent-worktrees ledger entry
// (if one was armed under `mode: auto`) may still need manual
// reconciliation. Must NOT point at `handoffs-check --execute` -- that
// command only reconciles a stuck cutover AFTER a successor/candidate and a
// recorded spawn already exist, so it is exactly as ineffective for a
// pre-consumption abort as the advisory `cancel-handoff` itself replaced
// (PR #4570 review round 5). Point at retrying `cancel-handoff` directly
// instead, since that is the one primitive that can actually cancel it.
function ledgerFailureNote(reason) {
  return (
    `Could not confirm agent-worktrees' own pending-handoff ledger entry was ` +
    `cancelled${reason ? ` (${reason})` : ""}. If one was armed under ` +
    "`mode: auto`, run `agent-worktrees cancel-handoff --worktree-id <id> " +
    "--token <handoffId>` to retry the cancellation directly (the command " +
    "already emits JSON unconditionally -- no --json flag exists to pass)."
  );
}

// File-backed abort participates in the SAME `.consume.lock` protocol
// `consumeFileHandoffOnce` uses (open the lock file exclusively, re-read the
// record while holding it, then write) -- without this, an abort racing a
// real consume could each read `consumed: false`, both "succeed", and
// whichever atomic write lands last would silently win: either resurrecting
// an aborted handoff or overwriting a real consumer's claim with an aborted
// marker.
export function abortFileHandoff(
  cwd, sid, handoffId, explicitPath, reason,
  { get = agentWorktreesGet, execute = runCli } = {},
) {
  const found = readFileHandoff(cwd, sid, handoffId, explicitPath, { get, execute });
  if (!found) {
    return { ok: false, kind: "file", message: "File-backed handoff was not found." };
  }
  const lockPath = `${found.path}.consume.lock`;
  const acquired = acquireFileHandoffLockWithReclaim(
    lockPath, sid, () => `handoff ${found.record.id || found.path}`,
  );
  if (!acquired.ok) return { ...acquired, kind: "file", id: found.record.id };
  const lockFd = acquired.lockFd;
  try {
    const current = readFileHandoff(cwd, sid, handoffId, found.path, { get, execute });
    if (!current) {
      return {
        ok: false,
        kind: "file",
        id: found.record.id,
        message: `Handoff ${found.record.id || found.path} disappeared or became ` +
          "unreadable while locked for abort; refusing to guess at its prior contents.",
      };
    }
    if (current.record.kind !== "context-handoff" || current.record.storage !== "file") {
      return {
        ok: false,
        kind: "file",
        id: current.record.id || null,
        message: `${found.path} does not look like a file-backed context-handoff ` +
          "record (unexpected kind/storage); refusing to mutate it.",
      };
    }
    if (current.record.consumed) {
      return {
        ok: false,
        kind: "file",
        id: current.record.id,
        message: current.record.aborted
          ? `Handoff ${current.record.id || current.path} was already aborted.`
          : `Handoff ${current.record.id || current.path} was already consumed by ` +
            `session \`${current.record.consumedBySession || "unknown"}\`; too late to abort.`,
      };
    }
    // Fence the ledger BEFORE the destructive write, not after: a successor
    // can already be associated as the ledger handoff's `candidate`
    // (mid-cutover) while the file record itself is still unconsumed --
    // marking it aborted in that case would destroy the baton an in-flight
    // pickup is actively consuming, even though cancel_handoff itself
    // correctly refuses to touch the ledger entry (PR #4570 review round
    // 17). This is a read-only PEEK (`dryRun: true`): the real cancellation
    // is committed only AFTER writeJsonAtomic itself succeeds below, so a
    // failed write (e.g. permission/disk/rename failure) never leaves the
    // ledger showing "cancelled" (and the predecessor possibly restored to
    // head) while the file record remains genuinely unconsumed (PR #4570
    // review round 18).
    const peek = cancelHandoffInRecord(cwd, current.record.sessionId, current.record.id, execute, { dryRun: true });
    if (!peek.checked) {
      // Fail CLOSED, not open -- see the identical note on the task path
      // above (PR #4570 review round 19).
      return {
        ok: false,
        kind: "file",
        id: current.record.id,
        message: `Could not verify whether handoff ${current.record.id || current.path} has an ` +
          `associated successor candidate (${peek.reason || "the ledger fence could not be checked"}) ` +
          "-- refusing to abort it until the ledger can be inspected.",
      };
    }
    if (peek.raw?.candidate) {
      return {
        ok: false,
        kind: "file",
        id: current.record.id,
        message: `Handoff ${current.record.id || current.path} already has an associated ` +
          `successor candidate (\`${peek.raw.candidate}\`) mid-pickup -- refusing to abort it.`,
      };
    }
    const aborted = {
      ...current.record,
      consumed: true,
      consumedAt: new Date().toISOString(),
      consumedBySession: null,
      aborted: true,
      abortedBySession: sid || null,
      abortReason: reason || null,
    };
    writeJsonAtomic(current.path, aborted);
    // Commit the real ledger cancellation only now, after the write is
    // confirmed -- see the peek comment above. A residual race (a candidate
    // associated in the narrow window between the peek and this commit)
    // still isn't fully eliminated; that's the same cross-process gate/lock
    // design tracked by
    // https://github.com/ThomasMichon/copilot-extensions/issues/4619, and
    // this commit call will itself decline to cancel (reporting
    // `cancelled: false`) rather than silently succeeding over it.
    const ledger = cancelHandoffInRecord(cwd, current.record.sessionId, current.record.id, execute);
    // Best-effort: the file record's own `sessionId` IS the predecessor
    // session -- mark its session-state handoff-request marker aborted too
    // (see the identical note on the task path above and cancelHandoffInRecord).
    if (current.record.sessionId) {
      try {
        markSessionStateHandoffConsumed(current.record.sessionId, {
          handoffId: aborted.id, aborted: true, abortReason: reason || null,
        });
      } catch { /* best-effort */ }
    }
    return {
      ok: true,
      kind: "file",
      id: aborted.id,
      path: current.path,
      record: aborted,
      ledgerCancelled: ledger.cancelled,
      ...(ledger.cancelled ? {} : { ledgerNote: ledgerFailureNote(ledger.reason) }),
    };
  } finally {
    try { closeSync(lockFd); } catch { /* best-effort */ }
    try { unlinkSync(lockPath); } catch { /* already gone */ }
  }
}


