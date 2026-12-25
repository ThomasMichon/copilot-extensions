import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { createPressureMonitor } from "../extensions/context-handoff/pressure-monitor.mjs";
import { createWarningDeduplicator } from "../extensions/context-handoff/warning-dedup.mjs";

function makeRepo(configText) {
  const root = mkdtempSync(join(tmpdir(), "pressure-monitor-test-"));
  mkdirSync(join(root, ".git"));
  mkdirSync(join(root, ".context-handoff"));
  const cfgPath = join(root, ".context-handoff", "config.yaml");
  writeFileSync(cfgPath, configText, "utf-8");
  return { root, cfgPath };
}

function makeHarness({ cwd, nativeTools = false, triggerResult = null, sendImpl = null }) {
  const handlers = new Map();
  const logs = [];
  const sends = [];
  const state = {
    sessionId: "sess-pm-1",
    cwd,
    turnCount: 1,
    firstUserPrompt: "Continue work",
    filesModified: new Map(),
    toolInvocations: [],
    currentTokens: 0,
    tokenLimit: 1000,
    conversationTokens: 0,
    systemTokens: 0,
    toolDefinitionsTokens: 0,
    messagesLength: 1,
    lastUtilization: 0,
    softReminderSent: false,
    hardReminderSent: false,
    softLogShown: false,
    hardLogShown: false,
    handoffGenerated: false,
    forceTriggered: false,
    blockMutatingTools: false,
    windowRevision: 0,
    nativeContext: null,
    fusionPhaseUsage: null,
    fusionNudgeSent: false,
    authorizationEvidence: null,
    pendingHandoff: null,
  };
  const session = {
    sessionId: state.sessionId,
    rpc: {
      tools: {
        async getCurrentMetadata() {
          return {
            tools: nativeTools
              ? [
                { name: "get_context_remaining" },
                { name: "session_artifacts" },
                { name: "session_history" },
                { name: "new_context" },
              ]
              : [],
          };
        },
      },
    },
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
      return () => {};
    },
    log(message, options) {
      logs.push({ message, options });
    },
    async send(payload) {
      if (sendImpl) return sendImpl(payload);
      sends.push(payload);
    },
  };
  const emit = async (event, data = {}) => {
    for (const fn of handlers.get(event) || []) {
      await fn({ type: event, data });
    }
  };
  const warnings = createWarningDeduplicator((message, options) => session.log(message, options));
  const core = {
    copilotHome: () => join(cwd, ".copilot-home"),
    triggerHandoff: async () => triggerResult || {
      ok: true,
      stored: { storage: "file", id: "handoff-pm-1", metadata: { worktree: "wt-1" } },
      seed: "Task: Continue | Resume: /consume-handoff to take over | Recovery: context-handoff file:handoff-pm-1",
      manualInstructions: "Manual fallback recipe for handoff-pm-1.",
      pickup: { pickedUp: false, spawnInFlight: true, via: [] },
    },
    attemptWorktreeSync: async () => ({ attempted: false, synced: false, reason: "skipped" }),
    waitForWorktreeSyncToSettle: async () => ({ waited: false, settled: true }),
  };
  const monitor = createPressureMonitor({
    state,
    core,
    approveAll: () => ({ kind: "approve" }),
    warnOnce: (key, message, options) => warnings.warnOnce(key, message, options),
    clearWarnings: (key) => warnings.clear(key),
    getSession: () => session,
    getIntentObservation: () => ({ emergencyFacts: () => null }),
    collectHandoffData: (sid) => ({
      data: {
        sessionId: sid,
        cwd,
        branch: "dev",
        turnCount: 1,
        contextUtilization: "80%",
        generatedAt: new Date().toISOString(),
      },
    }),
  });
  monitor.bindConfig(cwd);
  monitor.attach(session);
  return { monitor, state, session, emit, logs, sends };
}

test("awaitConfig returns the reloaded configuration after a mid-session config edit", async () => {
  const { root, cfgPath } = makeRepo("mode: auto\n");
  try {
    const { monitor } = makeHarness({ cwd: root });
    assert.equal((await monitor.awaitConfig()).mode, "auto");

    writeFileSync(cfgPath, "mode: manual-only\n", "utf-8");
    const future = new Date(Date.now() + 5000);
    utimesSync(cfgPath, future, future);
    await monitor.refreshConfig();

    assert.equal((await monitor.awaitConfig()).mode, "manual-only");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("session.idle revalidates queued nudges and drops stale high-usage nudges after usage falls", async () => {
  const { root } = makeRepo("mode: manual-only\n");
  try {
    const { emit, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });
    // Usage falls back to 30% before session.idle fires.
    await emit("session.usage_info", { currentTokens: 300, tokenLimit: 1000, messagesLength: 2 });
    await emit("session.idle");
    assert.equal(sends.length, 0, "falling usage before idle must drop the stale queued nudge");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

for (const [mode, nativeTools] of [["manual-only", false], ["auto", false], ["manual-only", true]]) {
  test(`soft and hard pressure guidance uses ${nativeTools ? "native" : mode} recovery`, async () => {
    const { root } = makeRepo(
      `mode: ${mode}\nnative_pressure: nudge\n` +
      "thresholds:\n  soft_percent: 55\n  hard_percent: 70\n  force_percent: 79\n",
    );
    try {
      const { emit, logs, sends } = makeHarness({ cwd: root, nativeTools });
      for (const [level, currentTokens] of [["soft", 560], ["hard", 710]]) {
        const logCount = logs.length;
        const sendCount = sends.length;
        await emit("session.usage_info", { currentTokens, tokenLimit: 1000, messagesLength: 5 });
        await emit("session.idle");

        const pressureLogs = logs.slice(logCount).filter(({ message }) =>
          /Context utilization|Native checkpoint/.test(message));
        assert.equal(pressureLogs.length, 1, `${level} warning`);
        assert.equal(sends.length, sendCount + 1, `${level} nudge`);
        const { message, options } = pressureLogs[0];
        const { prompt, source } = sends.at(-1);
        assert.equal(options.level, "warning");
        assert.equal(source, "system");

        if (nativeTools) {
          assert.match(message, level === "hard"
            ? /Native checkpoint boundary reached.*custom force\/cutover is suppressed/
            : /Native checkpoint preparation boundary reached/);
          assert.match(prompt, new RegExp(`\\[Context Handoff -- native\\].*${level} checkpoint boundary reached`));
          assert.match(prompt, /session_artifacts checkpoint/);
        } else if (mode === "auto") {
          assert.match(message, level === "hard" ? /Hand off NOW/ : /trigger the handoff directly/);
          assert.match(prompt, level === "hard"
            ? /trigger_handoff directly without asking first/
            : /trigger_handoff directly before the window gets tighter/);
        } else {
          for (const notice of [message, prompt]) {
            assert.match(notice, /save durable state or write a checkpoint if helpful/i);
            assert.match(notice, /keep working in the same session/);
            assert.match(notice, /manual-only does not start a successor/);
            assert.match(notice, /host auto-compaction at ~80% remains the fallback/);
            assert.doesNotMatch(notice, /Hand off NOW|trigger(?:_handoff| the handoff) directly/);
          }
        }
      }
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
}

test("autoForceHandoff sends manualInstructions as a system message when pickup is unconfirmed", async () => {
  const { root } = makeRepo("mode: auto\n");
  try {
    const { emit, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.usage_info", { currentTokens: 820, tokenLimit: 1000, messagesLength: 10 });
    await new Promise((resolve) => setTimeout(resolve, 40));

    assert.equal(sends.length, 1);
    assert.equal(sends[0].source, "system");
    assert.match(sends[0].prompt, /Manual fallback recipe for handoff-pm-1/);
    assert.match(sends[0].prompt, /Recovery: context-handoff file:handoff-pm-1/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("repeated failed Fusion phase nudge sends emit the phase warning at most once per window", async () => {
  const { root } = makeRepo("mode: manual-only\n");
  try {
    const { emit, logs } = makeHarness({
      cwd: root,
      nativeTools: true,
      sendImpl: async () => {
        throw new Error("send rejected");
      },
    });
    const highPhase = {
      inputTokens: 800,
      maxPromptTokens: 1000,
      model: "small-phase-model",
      fusion: { fusionId: "f-1", phaseKind: "plan" },
    };
    await emit("assistant.usage", highPhase);
    await emit("assistant.usage", highPhase);
    await emit("assistant.usage", highPhase);

    const phaseWarnings = logs.filter((entry) =>
      entry.message.includes("Multi-model phase prompt window"),
    );
    assert.equal(phaseWarnings.length, 1, "phase warning must be deduplicated across repeated failed sends");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
