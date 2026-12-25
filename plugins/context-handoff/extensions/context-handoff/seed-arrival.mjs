// Ephemeral, best-effort turn-1 recovery-seed arrival hint.
//
// Observes ONLY the first root `user.message` for a canonical
// `Recovery: context-handoff <task|file>:<id>` locator and fires at most one
// bounded, non-blocking, non-provisioning notification so a waiting predecessor
// can finish sooner. Authoritative pickup proof remains explicit baton
// consumption, worktree head binding, and durable task claims.
//
// Design invariants (per visions/plugins/context-handoff/README.md):
//   - Strictly in-memory and ephemeral: NEVER reads or writes
//     `client-metadata.json` (and therefore ignores any stale legacy
//     `context-handoff/prompt-receipt/v1/*` entries left by older versions).
//   - Bounded to turn 1: NEVER subscribes to `session.idle` or
//     `tool.execution_complete` and NEVER schedules retry timers.
//   - Zero transcript spam: absent or unavailable optional providers degrade
//     silently without emitting recurring chat warnings.

import { extractRecoveryLocatorFromPrompt } from "./cutover-seed.mjs";
import { SEED_ARRIVAL_TIMEOUT_MS } from "./cli-timeouts.mjs";
import { runCliAsync } from "./cli-runner.mjs";

async function defaultNotifySeedArrival({
  cwd,
  sid,
  locator,
  timeoutMs = SEED_ARRIVAL_TIMEOUT_MS,
  signal,
}) {
  if (!cwd || !sid || !locator || signal?.aborted) {
    return { notified: false, reason: "missing-context" };
  }
  const deadline = Date.now() + timeoutMs;
  const remaining = () => Math.max(1, deadline - Date.now());

  const worktreeResult = await runCliAsync(
    "agent-worktrees",
    ["get", "worktree-id", "--session-id", sid],
    { cwd, timeout: remaining(), allowProvision: false, signal },
  );
  if (!worktreeResult.ok || signal?.aborted) {
    return { notified: false, reason: "worktree-unavailable" };
  }
  const worktreeId = worktreeResult.stdout.trim();
  if (!worktreeId || Date.now() >= deadline) {
    return { notified: false, reason: "worktree-unavailable" };
  }

  const logResult = await runCliAsync(
    "agent-worktrees",
    [
      "activity-log",
      "context_handoff_prompt_received",
      "--worktree-id", worktreeId,
      "--session-id", sid,
      "--source", "context-handoff",
      "--field", `locator=${locator}`,
    ],
    { cwd, timeout: remaining(), allowProvision: false, signal },
  );
  return logResult.ok
    ? { notified: true, reason: "notified", worktreeId }
    : { notified: false, reason: "activity-unavailable", worktreeId };
}

export function registerSeedArrivalObservation(session, state, {
  notify = defaultNotifySeedArrival,
  timeoutMs = SEED_ARRIVAL_TIMEOUT_MS,
} = {}) {
  let disposed = false;
  let observedTurn1 = false;
  let status = "idle";
  let locator = null;
  let inFlight = Promise.resolve();
  let controller = null;

  const unsubscribe = session.on("user.message", (event) => {
    if (disposed || event?.agentId) return;
    const prompt = event?.data?.content;
    if (typeof prompt !== "string" || !prompt) return;

    state.turnCount = (state.turnCount || 0) + 1;
    if (!state.firstUserPrompt) state.firstUserPrompt = prompt;

    if (observedTurn1 || state.turnCount !== 1) return;
    observedTurn1 = true;

    const parsed = extractRecoveryLocatorFromPrompt(prompt);
    if (!parsed) {
      status = "no-locator";
      return;
    }

    locator = `${parsed.kind}:${parsed.id}`;
    status = "pending";
    const sid = state.sessionId || session.sessionId || null;
    const cwd = state.cwd || process.cwd();

    if (!sid || sid === "unknown") {
      status = "settled-unavailable";
      return;
    }

    controller = new AbortController();
    const activeController = controller;
    // Defer notification off the synchronous prompt-callback stack.
    inFlight = new Promise((resolve) => {
      queueMicrotask(() => {
        if (disposed || activeController.signal.aborted) {
          status = "disposed";
          resolve();
          return;
        }
        Promise.resolve()
          .then(() => notify({
            cwd,
            sid,
            locator,
            timeoutMs,
            signal: activeController.signal,
          }))
          .then((result) => {
            if (!disposed) {
              status = result?.notified ? "notified" : "settled-unavailable";
            }
          })
          .catch(() => {
            if (!disposed) status = "settled-unavailable";
          })
          .finally(() => {
            if (controller === activeController) controller = null;
            resolve();
          });
      });
    });
  });

  return {
    get status() {
      return status;
    },
    get locator() {
      return locator;
    },
    async settle() {
      await inFlight;
    },
    async dispose() {
      disposed = true;
      if (typeof unsubscribe === "function") unsubscribe();
      if (controller) {
        controller.abort();
        controller = null;
      }
      await inFlight;
    },
  };
}
