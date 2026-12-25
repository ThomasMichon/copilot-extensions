import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { buildCutoverSeed } from "../extensions/context-handoff/cutover-seed.mjs";
import { registerSeedArrivalObservation } from "../extensions/context-handoff/seed-arrival.mjs";

function createFakeSession(sessionId = "session-1") {
  const handlers = new Map();
  const logs = [];
  return {
    sessionId,
    logs,
    handlers,
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
      return () => {
        const list = handlers.get(event) || [];
        const index = list.indexOf(fn);
        if (index >= 0) list.splice(index, 1);
      };
    },
    log(message, options) {
      logs.push({ message, options });
    },
    emit(event, data = {}, extra = {}) {
      for (const fn of handlers.get(event) || []) {
        fn({ type: event, data, ...extra });
      }
    },
  };
}

test("seed-arrival notifies once asynchronously on turn 1 without blocking callback", async () => {
  const session = createFakeSession("sess-turn1");
  const state = { sessionId: "sess-turn1", cwd: process.cwd(), turnCount: 0, firstUserPrompt: null };
  const calls = [];
  let ranSynchronously = false;

  const obs = registerSeedArrivalObservation(session, state, {
    async notify(input) {
      ranSynchronously = true;
      calls.push(input);
      return { notified: true, reason: "notified" };
    },
  });

  const seed = buildCutoverSeed("task", "task-abc123", "Continue rebuild");
  session.emit("user.message", { content: seed });

  assert.equal(ranSynchronously, false, "notification must not run synchronously inside callback");
  assert.equal(state.turnCount, 1);
  assert.equal(state.firstUserPrompt, seed);
  assert.equal(obs.locator, "task:task-abc123");

  await obs.settle();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].locator, "task:task-abc123");
  assert.equal(calls[0].sid, "sess-turn1");
  assert.equal(obs.status, "notified");
  assert.equal(session.logs.length, 0);

  // Subsequent turns containing a locator are ignored (strictly bounded to turn 1).
  session.emit("user.message", { content: buildCutoverSeed("file", "handoff-later", "Later") });
  await obs.settle();
  assert.equal(calls.length, 1);
  assert.equal(state.turnCount, 2);
  await obs.dispose();
});

test("regression #16238: unavailable backend degrades silently with zero retries and zero chat warnings", async () => {
  const session = createFakeSession("sess-unavail");
  const state = { sessionId: "sess-unavail", cwd: process.cwd(), turnCount: 0, firstUserPrompt: null };
  let attempts = 0;

  const obs = registerSeedArrivalObservation(session, state, {
    async notify() {
      attempts += 1;
      return { notified: false, reason: "worktree-unavailable" };
    },
  });

  // Never subscribes to session.idle or tool.execution_complete retry loops.
  assert.equal(session.handlers.has("session.idle"), false);
  assert.equal(session.handlers.has("tool.execution_complete"), false);

  session.emit("user.message", {
    content: buildCutoverSeed("task", "task-disabled-backend", "Disabled backend"),
  });
  await obs.settle();

  assert.equal(attempts, 1);
  assert.equal(obs.status, "settled-unavailable");
  assert.equal(session.logs.length, 0, "unavailable backend must emit zero chat warnings");

  // Even a throwing notify callback degrades silently.
  const session2 = createFakeSession("sess-throw");
  const state2 = { sessionId: "sess-throw", cwd: process.cwd(), turnCount: 0, firstUserPrompt: null };
  const obs2 = registerSeedArrivalObservation(session2, state2, {
    async notify() {
      throw new Error("simulated transport error");
    },
  });
  session2.emit("user.message", {
    content: buildCutoverSeed("file", "handoff-throw", "Throwing backend"),
  });
  await obs2.settle();
  assert.equal(obs2.status, "settled-unavailable");
  assert.equal(session2.logs.length, 0);

  await obs.dispose();
  await obs2.dispose();
});

test("regression #16237: pre-existing legacy capture-only client-metadata.json never deadlocks, mutates, or spams", async () => {
  const root = mkdtempSync(join(tmpdir(), "seed-arrival-legacy-"));
  try {
    const sessionDir = join(root, "session-state", "sess-resumed");
    mkdirSync(sessionDir, { recursive: true });
    const legacyMetadataPath = join(sessionDir, "client-metadata.json");
    const legacyPayload = JSON.stringify({
      "context-handoff/prompt-receipt/v1/stale": {
        phase: "capture",
        identity: null,
        locator: "task:already-consumed-8-days-ago",
      },
    });
    writeFileSync(legacyMetadataPath, legacyPayload, "utf-8");

    const session = createFakeSession("sess-resumed");
    const state = { sessionId: "sess-resumed", cwd: root, turnCount: 0, firstUserPrompt: null };
    let attempts = 0;
    const obs = registerSeedArrivalObservation(session, state, {
      async notify() {
        attempts += 1;
        return { notified: false, reason: "worktree-unavailable" };
      },
    });

    // Ordinary resumed conversation (no seed) never touches client-metadata.json.
    session.emit("user.message", { content: "Continue work after resume" });
    await obs.settle();
    assert.equal(attempts, 0);
    assert.equal(obs.status, "no-locator");
    assert.equal(session.logs.length, 0);
    assert.equal(readFileSync(legacyMetadataPath, "utf-8"), legacyPayload);

    // Even a seeded session never writes or creates client-metadata.json.
    const freshSessionDir = join(root, "session-state", "sess-fresh");
    mkdirSync(freshSessionDir, { recursive: true });
    const session2 = createFakeSession("sess-fresh");
    const state2 = { sessionId: "sess-fresh", cwd: root, turnCount: 0, firstUserPrompt: null };
    const obs2 = registerSeedArrivalObservation(session2, state2, {
      async notify() {
        return { notified: false, reason: "worktree-unavailable" };
      },
    });
    session2.emit("user.message", {
      content: buildCutoverSeed("task", "task-fresh-1", "Fresh seed"),
    });
    await obs2.settle();
    assert.equal(existsSync(join(freshSessionDir, "client-metadata.json")), false);
    assert.equal(session2.logs.length, 0);

    await obs.dispose();
    await obs2.dispose();
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("sub-agent prompts are ignored and disposal aborts in-flight notification cleanly", async () => {
  const session = createFakeSession("sess-dispose");
  const state = { sessionId: "sess-dispose", cwd: process.cwd(), turnCount: 0, firstUserPrompt: null };
  let aborted = false;

  const obs = registerSeedArrivalObservation(session, state, {
    notify({ signal }) {
      return new Promise((resolve) => {
        signal.addEventListener("abort", () => {
          aborted = true;
          resolve({ notified: false, reason: "aborted" });
        }, { once: true });
      });
    },
  });

  // Sub-agent message is ignored completely.
  session.emit("user.message", {
    content: buildCutoverSeed("task", "task-subagent", "Subagent"),
  }, { agentId: "child-agent" });
  assert.equal(state.turnCount, 0);
  assert.equal(obs.status, "idle");

  // Real root turn-1 message starts in-flight notify; dispose aborts it.
  session.emit("user.message", {
    content: buildCutoverSeed("task", "task-root", "Root"),
  });
  await new Promise((resolve) => setImmediate(resolve));
  await obs.dispose();
  assert.equal(aborted, true);
  assert.equal(session.logs.length, 0);
});

test("default seed-arrival path and runCliAsync respect shared deadline and abort signal", async () => {
  const { runCliAsync } = await import("../extensions/context-handoff/cli-runner.mjs");
  const { waitForWorktreeSyncToSettle } = await import("../extensions/context-handoff/handoff-core.mjs");

  // Already-aborted signal returns immediately without spawning.
  const abortedController = new AbortController();
  abortedController.abort();
  const abortedResult = await runCliAsync(process.execPath, ["-e", "process.exit(0)"], {
    cwd: process.cwd(),
    timeout: 2000,
    signal: abortedController.signal,
  });
  assert.equal(abortedResult.ok, false);
  assert.equal(abortedResult.reason, "aborted");

  // Zero/expired timeout returns immediately without spawning.
  const expiredResult = await runCliAsync(process.execPath, ["-e", "process.exit(0)"], {
    cwd: process.cwd(),
    timeout: 0,
  });
  assert.equal(expiredResult.ok, false);
  assert.equal(expiredResult.reason, "timeout");

  // Active abort signal cancels an in-flight child promptly.
  const liveController = new AbortController();
  const start = Date.now();
  const pending = runCliAsync(process.execPath, ["-e", "setTimeout(() => {}, 10000)"], {
    cwd: process.cwd(),
    timeout: 5000,
    signal: liveController.signal,
  });
  setTimeout(() => liveController.abort(), 50);
  const cancelled = await pending;
  assert.equal(cancelled.ok, false);
  assert.ok(Date.now() - start < 2000, "abort should cancel in-flight command quickly");

  // Default seed-arrival notify path settles cleanly without throwing or spamming
  // when run against a non-worktree temp directory.
  const scratchDir = mkdtempSync(join(tmpdir(), "seed-arrival-default-"));
  try {
    const session = createFakeSession("sess-default-path");
    const state = { sessionId: "sess-default-path", cwd: scratchDir, turnCount: 0, firstUserPrompt: null };
    const obs = registerSeedArrivalObservation(session, state, { timeoutMs: 300 });
    session.emit("user.message", {
      content: buildCutoverSeed("task", "task-default-path", "Default notify"),
    });
    await obs.settle();
    assert.equal(obs.status, "settled-unavailable");
    assert.equal(session.logs.length, 0);
    await obs.dispose();

    // Exercise waitForWorktreeSyncToSettle's polling delay branch (sleep) cleanly.
    const settle = await waitForWorktreeSyncToSettle(scratchDir, {
      timeoutMs: 120,
      pollMs: 20,
      startGraceMs: 40,
    });
    assert.equal(settle.settled, true);
  } finally {
    rmSync(scratchDir, { recursive: true, force: true });
  }
});
