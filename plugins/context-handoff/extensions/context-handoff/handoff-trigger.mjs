// Handoff pickup signaling, worktree recording, manual fallback recipes, and trigger flow.
import { DEFAULT_HANDOFF_MODE, automaticHandoffEnabled } from "./mode.mjs";
import { cliJson, describeCliError, HANDOFF_CLI_PATH, runCli } from "./cli-runner.mjs";
import {
  agentWorktreesGet,
  checkRepositoryHosting,
} from "./worktree-queries.mjs";
import {
  agentDispatchJson,
  buildSeedForStored,
  readSessionStateHandoff,
  recoverStoredHandoff,
  storeHandoff,
  writeSessionStateHandoff,
} from "./baton-store.mjs";
import { worktreeHeadState } from "./handoff-consume.mjs";

export function noteHandoffInRecord(
  cwd, sid, ref, title, liveCutover = false, execute = runCli,
) {
  const argv = ["note-handoff"];
  if (ref) argv.push("--task", ref);
  if (title) argv.push("--title", title);
  if (sid) argv.push("--session-id", sid);
  if (liveCutover) argv.push("--live-cutover");
  try {
    const raw = JSON.parse(
      execute("agent-worktrees", argv, { cwd, timeout: 5000 }), // marketplace-isolation: allow agent-worktrees-management
    );
    return {
      noted: Boolean(raw?.noted),
      liveCutover: Boolean(raw?.live_cutover),
      raw,
      error: null,
    };
  } catch (error) {
    return {
      noted: false, liveCutover: false, raw: null,
      error: describeCliError(error),
    };
  }
}

function logHandoffActivity(
  cwd,
  sid,
  worktreeId,
  stored,
  sessionStatePath,
  execute = runCli,
) {
  if (!worktreeId) return { logged: false };
  try {
    execute("agent-worktrees", [
      "activity-log",
      "handoff_requested",
      "--worktree-id", worktreeId,
      "--session-id", sid || "",
      "--source", "context-handoff",
      "--field", `handoff_id=${stored.id}`,
      "--field", `storage=${stored.storage}`,
      "--field", `session_state=${sessionStatePath}`,
      // `process.ppid`, NOT `process.pid`: this MCP-extension host runs as a
      // direct child of the actual `copilot` CLI process, so its own pid is
      // never the process the status-monitor daemon needs to identify and
      // eventually retire -- recording `process.pid` here fed a wrong "expected
      // copilot pid" into the daemon's spawn/retire identity check, which
      // (harmlessly for spawning, but permanently for retiring, since a failed
      // attempt was recorded as "handled") silently stranded every predecessor
      // pane past the first handoff on a worktree. The daemon now resolves the
      // authoritative pid itself via a live mux binding lookup and no longer
      // gates on this value, but it stays correct here as defense in depth and
      // for any future consumer that reads it verbatim.
      "--field", `predecessor_pid=${process.ppid}`,
    ], {
      cwd,
      timeout: 5000,
      stdio: "ignore",
    });
    return { logged: true };
  } catch (error) {
    return { logged: false, error: describeCliError(error) };
  }
}


function worktreeSuccessorRecorded(cwd, stored, predecessorSessionId, execute = runCli) {
  const worktreeId = stored.metadata?.worktree || null;
  const head = worktreeHeadState(cwd, worktreeId, execute);
  if (!head || !head.tracked) return { pickedUp: false, worktreeId, head };
  const pending = Array.isArray(head.pending_handoffs) ? head.pending_handoffs : [];
  const matching = pending.find((item) => item?.token === stored.id) || null;
  const headSession = head.head_session || null;
  const candidate = matching?.candidate || null;
  return {
    pickedUp:
      Boolean(candidate)
      || Boolean(headSession && headSession !== predecessorSessionId),
    worktreeId,
    head,
    candidate,
    headSession,
  };
}

// A weaker, earlier signal than `worktreeSuccessorRecorded`: the resident
// status-monitor logs `handoff_cutover_spawn` as soon as it claims the token
// and opens the successor pane -- well before that successor's own Copilot
// process has cold-started far enough to run its `sessionStart` hook and
// flip the worktree's head session (which is what `worktreeSuccessorRecorded`
// actually waits for). Real cold-starts routinely take 40-90+ seconds, so
// surfacing this earlier "spawn acknowledged" state lets the predecessor stop
// waiting/report progress sooner instead of looking like nothing happened.
function worktreeSpawnInFlight(cwd, stored, execute = runCli) {
  const worktreeId = stored.metadata?.worktree || null;
  if (!worktreeId) return { inFlight: false, worktreeId };
  let raw;
  try {
    raw = execute(
      "agent-worktrees",
      ["activity", "--worktree-id", worktreeId, "--event", "handoff_cutover_spawn", "--json"],
      { cwd, timeout: 10000 },
    );
  } catch (error) {
    return { inFlight: false, worktreeId, error: describeCliError(error) };
  }
  const lines = String(raw || "").split("\n").map((line) => line.trim()).filter(Boolean);
  for (const line of lines) {
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      continue;
    }
    if (String(event?.handoff_token || "") === stored.id) {
      return { inFlight: true, worktreeId, event };
    }
  }
  return { inFlight: false, worktreeId };
}

// The deterministic "did my launch actually land" signal (Phase 3 item 3):
// the successor's own extension.mjs greps its first submitted prompt for the
// exact recovery locator (see cutover-seed.mjs's extractRecoveryLocatorFromPrompt)
// and best-effort logs a `context_handoff_prompt_received` activity event --
// distinct from agent-worktrees' own numbered-handoff `handoff_token` identity
// space (used by `handoff_cutover_spawn`), so this uses its own `locator`
// field carrying context-handoff's own task/file id, unambiguously.
export function logHandoffPromptReceived(
  cwd,
  worktreeId,
  sid,
  locator,
  execute = runCli,
) {
  if (!worktreeId || !locator) return { logged: false };
  try {
    execute("agent-worktrees", [
      "activity-log",
      "context_handoff_prompt_received",
      "--worktree-id", worktreeId,
      "--session-id", sid || "",
      "--source", "context-handoff",
      "--field", `locator=${locator}`,
    ], { cwd, timeout: 5000, stdio: "ignore" });
    return { logged: true };
  } catch (error) {
    return { logged: false, error: describeCliError(error) };
  }
}

// Prompt observation has no command/runtime fallback. Missing resident readiness

function worktreePromptReceived(cwd, stored, execute = runCli) {
  const worktreeId = stored.metadata?.worktree || null;
  if (!worktreeId) return { received: false, worktreeId };
  const expected = `${stored.storage === "agent-dispatch" ? "task" : "file"}:${stored.id}`;
  let raw;
  try {
    raw = execute(
      "agent-worktrees",
      [
        "activity", "--worktree-id", worktreeId,
        "--receipt-locator", expected,
        "--event", "context_handoff_prompt_received", "--json",
      ],
      { cwd, timeout: 10000 },
    );
  } catch (error) {
    return { received: false, worktreeId, error: describeCliError(error) };
  }
  const lines = String(raw || "").split("\n").map((line) => line.trim()).filter(Boolean);
  for (const line of lines) {
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      continue;
    }
    if (event?.received === true || String(event?.locator || "") === expected) {
      return { received: true, worktreeId, event };
    }
  }
  return { received: false, worktreeId };
}

export function dispatchTaskConsumed(cwd, taskId, execute = runCli) {
  if (!taskId) return { consumed: false, task: null };
  const task = agentDispatchJson(["show", taskId], cwd, execute);
  const status = String(task?.status || "");
  // `abandoned` is what an ABORT sets via `agent-dispatch abandon` (see
  // abortHandoffTask) -- it must never be confused with a genuine successor
  // pickup, or triggerHandoff()'s bounded wait could observe an in-flight
  // abort mid-race and report "pickup acknowledged", suppressing manual
  // fallback even though nobody actually consumed the handoff.
  return {
    consumed: Boolean(task && !["proposed", "queued", "abandoned"].includes(status)),
    task,
  };
}

function requestAgentBridgeHandoff(
  cwd,
  sid,
  stored,
  seed,
  execute = runCli,
) {
  const worktreeId = stored.metadata?.worktree || null;
  if (!worktreeId) {
    return { attempted: false, accepted: false, reason: "no-worktree" };
  }
  try {
    const response = cliJson(
      "agent-bridge",
      [
        "handoff-request",
        "--worktree-id", worktreeId,
        "--session-id", sid || "",
        "--handoff-token", stored.id,
        "--seed", seed,
        "--json",
      ],
      cwd,
      5000,
      execute,
    );
    return { attempted: true, accepted: true, response };
  } catch (error) {
    return {
      attempted: true,
      accepted: false,
      error: describeCliError(error),
    };
  }
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function pickupSignals(cwd, sid, stored, sessionStatePath, execute = runCli) {
  const found = readSessionStateHandoff(sid);
  // Exclude a record an abort marked `aborted: true` -- abortHandoffTask/
  // abortFileHandoff both set `consumed: true` on the session-state marker
  // (see markSessionStateHandoffConsumed) purely so a later lookup stops
  // reporting a stale `consumed: false`, never to mean a successor actually
  // picked this handoff up.
  const sessionConsumed = Boolean(found?.record?.consumed) && !found?.record?.aborted;
  const worktree = worktreeSuccessorRecorded(cwd, stored, sid, execute);
  const dispatch = stored.storage === "agent-dispatch"
    ? dispatchTaskConsumed(cwd, stored.id, execute)
    : { consumed: false, task: null };
  const via = [];
  if (sessionConsumed) via.push("session-state-consumed");
  if (worktree.pickedUp) via.push("worktree-successor");
  if (dispatch.consumed) via.push("dispatch-consumed");
  let promptReceived = { received: false, worktreeId: worktree.worktreeId };
  if (via.length === 0) {
    // Only worth a separate CLI round-trip when full pickup isn't already
    // confirmed some other way.
    promptReceived = worktreePromptReceived(cwd, stored, execute);
    if (promptReceived.received) via.push("prompt-received");
  }
  const pickedUp = via.length > 0;
  // Only worth a separate CLI round-trip when full pickup hasn't already
  // been confirmed -- the spawn marker is strictly implied by pickedUp.
  const spawn = pickedUp
    ? { inFlight: true, worktreeId: worktree.worktreeId }
    : worktreeSpawnInFlight(cwd, stored, execute);
  return {
    pickedUp,
    spawnInFlight: spawn.inFlight,
    via,
    sessionState: {
      path: sessionStatePath,
      consumed: sessionConsumed,
    },
    worktree,
    dispatch,
    promptReceived,
    spawn,
  };
}

// Store a handoff, preferring an agent-dispatch task (durable/browsable) when a
// coordinator is reachable, else a one-time worktree-state file. Mirrors the
// extension's save_handoff_prompt store selection. Returns:
//   { storage: "agent-dispatch"|"file", id, taskId?, path?, metadata }
// On failure returns a storage:null result with the resolver/write diagnostic.

export function manualFallbackInstructions(
  stored,
  seed,
  { spawnInFlight = false, automaticCutoverDisabled = false } = {},
) {
  const location = stored.storage === "agent-dispatch"
    ? `agent-dispatch task ${stored.id}`
    : `file handoff ${stored.id}`;
  // automaticCutoverDisabled takes priority over spawnInFlight: mode being
  // disabled means THIS call never requested an automatic spawn, but the
  // pickup probe can still observe a stale/unrelated spawn-in-flight marker
  // (e.g. a manual successor's own registration, or a leftover marker from
  // an earlier auto-mode attempt) -- claiming "the automatic cutover should
  // complete" in that case would directly contradict the disabled-mode
  // truth (Copilot review finding on PR #3041).
  if (automaticCutoverDisabled) {
    return (
      `Handoff stored as ${location}. Automatic cutover is disabled ` +
      "(`.context-handoff/config.yaml`'s `mode` is not `auto`), so no " +
      "successor pane was requested and none will be spawned automatically -- " +
      "this is expected, not a failure. Open (or ask the operator to open) " +
      "the successor session yourself, then run `/consume-handoff`. If that " +
      "command is unavailable, use the context-handoff payload-local CLI and " +
      "pass only the trailing `task:<id>` or `file:<id>` token to " +
      "`consume --locator`.\n\n" +
      "You MUST give the user the following handoff seed prompt VERBATIM " +
      "-- do not paraphrase, summarize, or invent your own wording:\n\n" +
      "```text\n" +
      `${seed}\n` +
      "```"
    );
  }
  if (spawnInFlight) {
    return (
      `Handoff stored as ${location}. A successor session has already been ` +
      "spawned and is starting up -- real Copilot cold-start (loading MCP " +
      "servers/skills before it can run its own sessionStart hook) routinely " +
      "takes longer than this tool's short wait, so this is the expected " +
      "in-progress state, not a failure. No action is usually needed; the " +
      "automatic cutover should complete once the successor finishes " +
      "starting. If you'd rather not wait, or want a backup, run " +
      "`/consume-handoff` in the successor session yourself, or use the " +
      "context-handoff payload-local CLI and pass only the trailing " +
      "`task:<id>` or `file:<id>` token to `consume --locator`.\n\n" +
      "You MUST give the user the following handoff seed prompt VERBATIM " +
      "-- do not paraphrase, summarize, or invent your own wording:\n\n" +
      "```text\n" +
      `${seed}\n` +
      "```"
    );
  }
  return (
    `Handoff stored as ${location}. No control system acknowledged the request ` +
    "during the grace window, so continue manually: open the successor session " +
    "in this worktree (or ask your control plane to pick up the pending handoff), " +
    "then run `/consume-handoff`. If that command is unavailable, use the " +
    "context-handoff payload-local CLI and pass only the trailing `task:<id>` " +
    "or `file:<id>` token to `consume --locator`. If you're waiting on an " +
    "automatic cutover and don't see a new successor appear within about a " +
    "minute, stop waiting and use the seed below yourself.\n\n" +
    "You MUST give the user the following handoff seed prompt VERBATIM " +
    "-- do not paraphrase, summarize, or invent your own wording:\n\n" +
    "```text\n" +
    `${seed}\n` +
    "```"
  );
}

export async function triggerHandoff(
  {
    promptText = null,
    sid,
    cwd,
    title = "",
    preferTask = true,
    handoffToken = null,
    // Waits only long enough for the CUTOVER to start (the resident
    // status-monitor's `handoff_cutover_spawn` marker, typically 10-25s),
    // not for the successor to actually finish cold-starting and consume the
    // handoff -- that part legitimately takes 40-90s+ and blocking on it
    // would make every real handoff feel hung. 30s used to be the ceiling
    // AND the only signal checked (full pickup), so a real cold-start meant
    // this almost always timed out reporting "no pickup" even when a cutover
    // was already under way; now the loop exits the moment a spawn is
    // observed, so 30s comfortably covers that without needing to grow.
    waitMs = 30000,
    // Live-cutover opt-in gate (`.context-handoff/config.yaml`'s `mode`):
    // only "auto" ever emits the `handoff_requested` activity event
    // agent-worktrees' resident status-monitor watches for, or pings
    // agent-bridge -- the two things that can cause an automatic successor
    // pane to spawn. Any other mode (the default, "manual-only") still
    // stores/seeds the handoff normally; it just never wires up automatic
    // pickup, so the operator/agent must consume it manually.
    mode = DEFAULT_HANDOFF_MODE,
    // Explicit, single-call opt-in that arms live-cutover signaling AS IF
    // `mode` were "auto", regardless of the configured mode -- never
    // inferred from config, never persisted, and never set by this module
    // itself. The sanctioned caller is a human-gated diagnostic trigger
    // (visions/mux-companion Companion "Cut over" button, or a direct
    // `handoff-cli.mjs trigger --force` invocation) exercising the SAME
    // graceful cutover path `mode: auto` runs automatically, while that
    // mode is not (yet) the operator's configured default -- see
    // `mux-companion-manual-cutover-diagnostics`. This does not weaken the
    // PR #3041 fix: an ordinary `trigger_handoff` call (the MCP tool the
    // agent itself invokes) never passes `force`, so an agent cannot cause
    // this on its own -- only an explicit, separate caller can.
    force = false,
    execute = runCli,
    store = storeHandoff,
    writeSessionState = writeSessionStateHandoff,
    noteHandoff = noteHandoffInRecord,
    logActivity = logHandoffActivity,
    requestBridge = requestAgentBridgeHandoff,
    checkHosting = checkRepositoryHosting,
    readPickupSignals = pickupSignals,
    sleepFn = sleep,
    // Called ONCE the baton is durably stored (right after store()/
    // writeSessionState() both succeed) -- the right place for a caller to
    // KICK OFF a best-effort side task (e.g. a worktree sync) that must
    // never run before storage is confirmed. Defaults to a no-op. Paired
    // with beforeArmPickup below (round-13 review finding: starting that
    // side task before the store was even attempted meant a store failure
    // could still leave it running, contradicting the "post-capture only"
    // contract).
    afterStore = () => {},
    // Awaited AFTER the baton is safely stored (`store()` above) but BEFORE
    // any live-pickup signal is armed (`noteHandoff`/activity log/bridge
    // request below) -- lets a caller defer live pickup until a best-effort
    // worktree sync settles (or times out), without ever delaying the
    // store itself. Defaults to a no-op so every other caller is
    // unaffected. Added for the force-tier path (round-12 review finding:
    // starting the sync merely CONCURRENTLY with the live trigger was not
    // enough -- a fast monitor could still launch a successor before the
    // sync had even begun; this closes that by construction rather than
    // narrowing it).
    beforeArmPickup = async () => {},
  },
) {
  const normalizedPrompt = String(promptText || "").trim();
  let stored;
  let handoffBody;
  let justStored = false;

  if (normalizedPrompt) {
    stored = store({
      promptText: normalizedPrompt,
      sid,
      cwd,
      title,
      preferTask,
    });
    if (!stored?.storage) {
      return {
        ok: false,
        reason: "store-failed",
        error: stored?.error || "No safe handoff store resolved.",
      };
    }
    handoffBody = normalizedPrompt;
    justStored = true;
  } else {
    const loaded = recoverStoredHandoff(cwd, sid, handoffToken, null, {}, execute);
    if (!loaded) {
      return {
        ok: false,
        reason: "not-found",
        error: "No saved handoff was found for this worktree.",
      };
    }
    stored = {
      storage: loaded.storage,
      id: loaded.id,
      taskId: loaded.taskId || null,
      path: loaded.path || null,
      metadata: loaded.metadata || null,
    };
    handoffBody = String(loaded.promptText || "").trim();
    // Re-verify immediately before arming, not just at the top of recovery:
    // loadStoredTaskHandoff/loadStoredFileHandoff's status/consumed checks
    // only protect the instant they run, and a concurrent abort landing
    // between that read and this write would otherwise still let this
    // trigger re-arm a token abort just retired (PR #4570 review round
    // 16). This narrows, but does not fully eliminate, the race -- a true
    // fix needs a shared atomic gate/lock between abort and recovery,
    // tracked separately rather than attempted here.
    const stillValid = recoverStoredHandoff(cwd, sid, handoffToken, null, {}, execute);
    if (!stillValid || stillValid.id !== loaded.id) {
      return {
        ok: false,
        reason: "not-found",
        error: "The saved handoff was retired (consumed/aborted) between recovery and arming.",
      };
    }
  }

  const seed = buildSeedForStored(stored);
  const sessionState = writeSessionState({
    sid,
    promptText: handoffBody,
    stored,
    seed,
  });
  if (!sessionState.ok) {
    return {
      ok: false,
      reason: "session-state-write-failed",
      stored,
      seed,
      error: sessionState.error,
    };
  }
  // The baton is now durably stored -- the earliest point a caller may
  // start a best-effort side task without risking it running ahead of (or
  // despite) a store failure above.
  afterStore();

  const autoEnabled = automaticHandoffEnabled(mode) || force;
  // Runs after the baton above is durably stored, but strictly before any
  // live-pickup signal below is armed -- see beforeArmPickup's own comment.
  // Only worth awaiting when a live signal can actually fire (manual-only
  // mode, the default, never arms pickup at all, so there is nothing to
  // gate and no reason to add the sync's latency to this call).
  if (autoEnabled) await beforeArmPickup();
  if (autoEnabled) {
    const admission = checkHosting(cwd, execute);
    if (!admission.ok) {
      const noteResult = noteHandoff(
        cwd, sid, stored.id, stored.metadata?.title || title, false,
      );
      return {
        ...admission, stored, seed, sessionState,
        automaticCutoverDisabled: true,
        worktreeSignal: {
          noted: Boolean(noteResult?.noted), liveCutoverArmed: false,
          noteError: noteResult?.error ?? null,
        },
        bridge: { attempted: false, accepted: false, reason: admission.reason },
        manualInstructions:
          "Automatic pickup was refused by repository hosting admission. " +
          "The stored baton remains available for deliberate manual consumption " +
          "from an eligible external harness.\n\n" + seed,
      };
    }
  }
  // `noteHandoff` (agent-worktrees `note-handoff`) always records this
  // handoff in the worktree's own ledger now, regardless of mode -- this is
  // the head-tracking/lineage state (a manually-consuming successor later
  // promotes itself over the stale head via `link-succession`, independent
  // of this ledger; see `promoteSuccessorHead`) that "manual" mode is
  // explicitly NOT supposed to withhold (only "off" disables handoff-state
  // management entirely, and this function is never reached under "off" --
  // every caller gates on `requireManualHandoffsEnabled` first).
  //
  // What "manual" mode DOES still withhold is the *live-cutover arming*:
  // `open_handoff()`'s `pending_handoffs` entry is independently scanned by
  // agent-worktrees' resident status-monitor (a session-state-file fallback
  // path lets it discover and claim a pending handoff with NO activity
  // event at all -- Copilot review finding on PR #3041), so the entry's
  // mere existence used to be conflated with "spawn a successor pane and
  // retire the predecessor for it." That conflation is now resolved on the
  // agent-worktrees side: `open_handoff`/`note-handoff` takes an explicit
  // `live_cutover` flag (default false, safe), and the monitor's own
  // spawn-eligibility gate (`_monitor_pending_handoff_request`) requires it
  // to be true. So this call is unconditional, but `liveCutover` -- passed
  // as `autoEnabled` -- is what actually decides whether the monitor may
  // ever act on it.
  const noteResult = noteHandoff(
    cwd, sid, stored.id, stored.metadata?.title || title, autoEnabled,
  );
  // Only "auto" mode emits the `handoff_requested` activity event
  // agent-worktrees' resident status-monitor watches for, or pings
  // agent-bridge -- both are how an automatic successor pane gets spawned.
  // Any other mode (the default, "manual-only") skips both: the handoff is
  // still fully stored/seeded/noted, but nothing wires up automatic pickup.
  const activity = autoEnabled
    ? logActivity(
      cwd,
      sid,
      stored.metadata?.worktree || null,
      stored,
      sessionState.path,
      execute,
    )
    : { logged: false, reason: "automatic-cutover-disabled" };
  const bridge = autoEnabled
    ? requestBridge(cwd, sid, stored, seed, execute)
    : { attempted: false, accepted: false, reason: "automatic-cutover-disabled" };

  const start = Date.now();
  let status = readPickupSignals(cwd, sid, stored, sessionState.path, execute);
  // Exit as soon as EITHER full pickup is confirmed OR a spawn is merely in
  // flight -- the latter means the automatic cutover is already under way,
  // so there is nothing more useful to learn by continuing to block; report
  // that progress instead of waiting out the full ceiling. When automatic
  // cutover is disabled, nothing will spawn during this window, so don't
  // block on it -- check once (a manually-launched successor may already
  // have consumed it) and move straight to manual instructions.
  while (
    autoEnabled
    && !status.pickedUp
    && !status.spawnInFlight
    && (Date.now() - start) < waitMs
  ) {
    await sleepFn(1000);
    status = readPickupSignals(cwd, sid, stored, sessionState.path, execute);
  }

  return {
    ok: true,
    stored,
    seed,
    sessionState,
    // Explicit, top-level flag so callers can branch on it directly instead
    // of re-deriving it from nested activity/bridge reason strings -- a
    // real, distinct outcome from "signaled but no pickup arrived" (Copilot
    // extension review finding on PR #3041: caller-facing text must not say
    // "signaled" when neither live-cutover trigger point ever ran).
    automaticCutoverDisabled: !autoEnabled,
    worktreeSignal: {
      // `noted`/`liveCutoverArmed` reflect what agent-worktrees actually
      // confirmed (Copilot review finding on PR #4493: these used to report
      // the requested state unconditionally -- true even when the CLI call
      // failed or the worktree was untracked, which the caller could never
      // detect). `noteResult.error` carries the failure detail when present.
      noted: Boolean(noteResult?.noted),
      liveCutoverArmed: Boolean(noteResult?.liveCutover),
      noteError: noteResult?.error ?? null,
      activity,
    },
    bridge,
    pickup: {
      ...status,
      waitedMs: Date.now() - start,
    },
    manualInstructions: status.pickedUp
      ? null
      : manualFallbackInstructions(stored, seed, {
        spawnInFlight: status.spawnInFlight,
        automaticCutoverDisabled: !autoEnabled,
      }),
  };
}


