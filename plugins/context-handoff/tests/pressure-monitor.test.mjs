import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { createExtensionTools } from "../extensions/context-handoff/extension-tools.mjs";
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

function makeHarness({
  cwd,
  nativeTools = false,
  triggerResult = null,
  sendImpl = null,
  getCurrentMetadata = null,
  getCurrentModel = null,
  onTriggerHandoff = null,
}) {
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
  const defaultMetadata = async () => ({
    tools: nativeTools
      ? [
        { name: "get_context_remaining" },
        { name: "session_artifacts" },
        { name: "session_history" },
        { name: "new_context" },
      ]
      : [],
  });
  const rpc = {
    tools: {
      getCurrentMetadata: getCurrentMetadata || defaultMetadata,
    },
  };
  if (getCurrentModel) {
    rpc.model = { getCurrent: getCurrentModel };
  }
  const session = {
    sessionId: state.sessionId,
    rpc,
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
  const emit = async (event, data = {}, extra = {}) => {
    for (const fn of handlers.get(event) || []) {
      await fn({ type: event, data, ...extra });
    }
  };
  const warnings = createWarningDeduplicator((message, options) => session.log(message, options));
  const core = {
    copilotHome: () => join(cwd, ".copilot-home"),
    triggerHandoff: async (args) => {
      if (onTriggerHandoff) onTriggerHandoff(args);
      return triggerResult || {
        ok: true,
        stored: { storage: "file", id: "handoff-pm-1", metadata: { worktree: "wt-1" } },
        seed: "Task: Continue | Resume: /consume-handoff to take over | Recovery: context-handoff file:handoff-pm-1",
        manualInstructions: "Manual fallback recipe for handoff-pm-1.",
        pickup: { pickedUp: false, spawnInFlight: true, via: [] },
      };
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

test("model switch to larger window drops stale 80% hard nudge and resumes cleanly on new limit", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    const sessionDir = join(root, ".copilot-home", "session-state", "sess-pm-1");
    mkdirSync(sessionDir, { recursive: true });
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: true });

    await emit("session.start", { selectedModel: "small-model" });
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 20 });
    await emit("session.model_change", { previousModel: "small-model", newModel: "large-model" });
    // Even if tools_updated arrives after model_change, stale 216k/272k usage must not replay.
    await emit("session.tools_updated", { model: "large-model" });
    await new Promise((resolve) => setTimeout(resolve, 75));
    await emit("session.idle");

    assert.equal(sends.length, 0, "stale 80% notice from previous model must not be emitted");
    assert.equal(state.tokenLimit, 0);
    assert.equal(state.currentTokens, 0);
    const sidecar = JSON.parse(readFileSync(join(sessionDir, "context.json"), "utf-8"));
    assert.equal(sidecar.utilizationPct, null);
    assert.equal(sidecar.tokenLimit, 0);

    // Delayed untagged pre-switch sample (same 272k limit before a new turn) is ignored.
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 20 });
    await emit("session.idle");
    assert.equal(sends.length, 0, "delayed untagged pre-switch sample must not repopulate window");
    assert.equal(state.tokenLimit, 0);

    // Fresh larger-window usage (35%) is accepted quietly without nudging.
    await emit("session.usage_info", { currentTokens: 329_632, tokenLimit: 952_000, messagesLength: 21 });
    await emit("session.idle");
    assert.equal(sends.length, 0, "35% on larger model must not nudge");
    assert.equal(state.tokenLimit, 952_000);
    assert.equal(state.currentTokens, 329_632);

    // When the larger model actually crosses 70%, the hard nudge fires for the new window.
    await emit("session.usage_info", { currentTokens: 700_000, tokenLimit: 952_000, messagesLength: 40 });
    await emit("session.idle");
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /74% \(700,000 \/ 952,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("equal-window model switch rejects delayed pre-switch sample then accepts post-switch turn", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 150_000, tokenLimit: 200_000, messagesLength: 10 });
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });

    // Delayed untagged sample with the same 200k limit before any turn on model-b is ignored.
    await emit("session.usage_info", { currentTokens: 150_000, tokenLimit: 200_000, messagesLength: 10 });
    await emit("session.idle");
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);

    // Once model-b starts a new turn, untagged 200k usage is accepted and nudges normally.
    await emit("assistant.turn_start", {});
    await emit("session.usage_info", { currentTokens: 152_000, tokenLimit: 200_000, messagesLength: 11 });
    await emit("session.idle");
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /76% \(152,000 \/ 200,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("context-tier switch invalidates pressure while subagent and effort-only model_change preserve it", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    // Subagent model changes (envelope agentId or data.source === "agent") must be ignored.
    await emit("session.model_change", { previousModel: "model-a", newModel: "child-model" }, { agentId: "sub-1" });
    await emit("session.model_change", { previousModel: "model-a", newModel: "child-model", source: "agent" });
    // Reasoning-effort-only change on the same model and tier must preserve valid pressure.
    await emit("session.model_change", {
      previousModel: "model-a",
      newModel: "model-a",
      contextTier: "default",
      reasoningEffort: "high",
    });
    await emit("session.idle");
    assert.equal(sends.length, 1, "subagent and effort-only model_change must keep valid root pressure");

    // Switching the same model to long_context invalidates stale default-tier pressure.
    await emit("session.usage_info", { currentTokens: 760, tokenLimit: 1000, messagesLength: 6 });
    await emit("session.model_change", {
      previousModel: "model-a",
      newModel: "model-a",
      previousContextTier: "default",
      contextTier: "long_context",
    });
    await emit("session.idle");
    assert.equal(sends.length, 1, "contextTier switch must invalidate queued default-tier nudge");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("idempotent tools_updated(B) -> B usage -> delayed model_change(A, B) preserves B usage", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    // tools_updated reports model-b first; must invalidate model-a and not replay stale usage.
    await emit("session.tools_updated", { model: "model-b" });
    await new Promise((resolve) => setTimeout(resolve, 75));
    assert.equal(state.tokenLimit, 0);

    // Fresh usage for model-b arrives and crosses hard threshold.
    await emit("session.usage_info", { currentTokens: 1500, tokenLimit: 2000, messagesLength: 6 });
    // Delayed model_change(A -> B) arrives after B is already active; must be a no-op.
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });
    await emit("session.idle");

    assert.equal(sends.length, 1, "delayed model_change for already-active model-b must not discard B usage");
    assert.match(sends[0].prompt, /75% \(1,500 \/ 2,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("async out-of-order usage_info cannot overwrite or nudge after a newer sample commits", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    let calls = 0;
    let releaseFirst;
    const firstEntered = new Promise((resolve) => {
      // resolved inside getCurrentMetadata
      releaseFirst = { notify: resolve, gate: null };
    });
    const firstGate = new Promise((resolve) => {
      releaseFirst.gate = resolve;
    });
    let forceTriggered = false;
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      onTriggerHandoff: () => { forceTriggered = true; },
      getCurrentMetadata: async () => {
        calls++;
        if (calls === 1) {
          releaseFirst.notify();
          await firstGate;
        }
        return { tools: [] };
      },
    });

    const staleSlow = emit("session.usage_info", { currentTokens: 820, tokenLimit: 1000, messagesLength: 8 });
    await firstEntered;
    // Newer 35% sample arrives on a larger limit and completes before the slow 82% sample resumes.
    await emit("session.usage_info", { currentTokens: 3500, tokenLimit: 10000, messagesLength: 9 });
    releaseFirst.gate();
    await staleSlow;
    await emit("session.idle");

    assert.equal(forceTriggered, false, "slow stale sample must not trigger force handoff");
    assert.equal(state.blockMutatingTools, false);
    assert.equal(state.currentTokens, 3500);
    assert.equal(state.tokenLimit, 10000);
    assert.equal(sends.length, 0, "slow stale sample must not emit a nudge");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("live model RPC detects silent model switches at idle, force confirmation, and tagged usage", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    let liveModel = { modelId: "model-a", contextTier: "default" };
    let triggerCount = 0;
    let forceMetadataCalls = 0;
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => liveModel,
      onTriggerHandoff: () => { triggerCount++; },
      getCurrentMetadata: async () => {
        forceMetadataCalls++;
        // On the force-tier fresh recheck (call #4 below), switch liveModel silently before confirmation.
        if (forceMetadataCalls === 4) {
          liveModel = { modelId: "model-c", contextTier: "long_context" };
        }
        return { tools: [] };
      },
    });

    // 1) Silent switch detected at session.idle drops stale nudge.
    await emit("session.usage_info", { currentTokens: 720, tokenLimit: 1000, messagesLength: 5 });
    liveModel = { modelId: "model-b", contextTier: "default" };
    await emit("session.idle");
    assert.equal(sends.length, 0, "silent model switch detected via RPC at idle must drop stale nudge");
    assert.equal(state.tokenLimit, 0);

    // 2) Tagged usage for model-b confirmed by RPC establishes model-b cleanly; stale tagged model-a is rejected.
    await emit("session.usage_info", { currentTokens: 900, tokenLimit: 1000, messagesLength: 6, model: "model-a" });
    assert.equal(state.tokenLimit, 0, "stale sample tagged with previous model must be ignored");
    await emit("session.usage_info", { currentTokens: 400, tokenLimit: 2000, messagesLength: 6, model: "model-b" });
    assert.equal(state.tokenLimit, 2000);

    // 3) Silent switch during force-tier confirmation cancels force handoff and tool blocking.
    await emit("session.usage_info", { currentTokens: 1700, tokenLimit: 2000, messagesLength: 9, model: "model-b" });
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(triggerCount, 0, "force handoff must abort when live model switched during confirmation");
    assert.equal(state.forceTriggered, false);
    assert.equal(state.blockMutatingTools, false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("model switch during idle config-reload does not clear the new model's queued nudge", async () => {
  const { root, cfgPath } = makeRepo("mode: manual-only\nnative_pressure: nudge\nthresholds:\n  soft_percent: 65\n  hard_percent: 75\n  force_percent: 79\n");
  try {
    let intercept = false;
    let enteredReload;
    let releaseReload;
    const reloadEntered = new Promise((resolve) => { enteredReload = resolve; });
    const reloadGate = new Promise((resolve) => { releaseReload = resolve; });
    const { emit, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentMetadata: async () => {
        if (intercept) {
          intercept = false;
          enteredReload();
          await reloadGate;
        }
        return { tools: [] };
      },
    });

    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 600, tokenLimit: 1000, messagesLength: 5 });

    // Edit config so idle triggers a reload re-evaluation of model-a's usage.
    writeFileSync(cfgPath, "mode: manual-only\nnative_pressure: nudge\nthresholds:\n  soft_percent: 55\n  hard_percent: 70\n  force_percent: 79\n", "utf-8");
    const future = new Date(Date.now() + 5000);
    utimesSync(cfgPath, future, future);
    intercept = true;

    const oldIdle = emit("session.idle");
    await reloadEntered;
    // While A's idle reload is in flight, switch to B and queue B's hard nudge.
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });
    await emit("session.usage_info", { currentTokens: 1500, tokenLimit: 2000, messagesLength: 6 });
    releaseReload();
    await oldIdle;

    // B's queued nudge must still be intact for B's idle!
    await emit("session.idle");
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /75% \(1,500 \/ 2,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("hard-to-soft downgrade does not resend soft after delivery and mixed thresholds fall back on limit change", async () => {
  const { root } = makeRepo(
    "mode: manual-only\nnative_pressure: nudge\nthresholds:\n  soft_tokens: 200000\n  hard_percent: 70\n  force_percent: 79\n",
  );
  try {
    const { emit, sends } = makeHarness({ cwd: root, nativeTools: false });
    // At 1,000,000 limit, soft=200k (20%), hard=700k (70%) is valid.
    await emit("session.usage_info", { currentTokens: 250_000, tokenLimit: 1_000_000, messagesLength: 4 });
    await emit("session.idle");
    assert.equal(sends.length, 1, "soft fires once");

    // Cross hard (71%), then drop back to 65% before idle: must NOT resend already-delivered soft.
    await emit("session.usage_info", { currentTokens: 710_000, tokenLimit: 1_000_000, messagesLength: 8 });
    await emit("session.usage_info", { currentTokens: 650_000, tokenLimit: 1_000_000, messagesLength: 7 });
    await emit("session.idle");
    assert.equal(sends.length, 1, "hard-to-soft downgrade must not resend already-delivered soft");

    // Now shrink tokenLimit to 272,000 where soft_tokens (200k) > hard_percent (190,400):
    // evaluatePressure falls back to defaults (55%/70%/79%), so 30% drops any queued nudge cleanly.
    await emit("session.usage_info", { currentTokens: 750_000, tokenLimit: 1_000_000, messagesLength: 9 });
    await emit("session.usage_info", { currentTokens: 80_000, tokenLimit: 272_000, messagesLength: 9 });
    await emit("session.idle");
    assert.equal(sends.length, 1, "mixed-threshold fallback on limit change must still drop stale pending nudge");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("generate_handoff_prompt aborts without latching handoffGenerated if windowRevision changes during facts()", async () => {
  const { root } = makeRepo("mode: auto\n");
  try {
    const state = {
      sessionId: "sess-gen-1",
      cwd: root,
      turnCount: 3,
      firstUserPrompt: "Do work",
      filesModified: new Map(),
      toolInvocations: [],
      currentTokens: 750,
      tokenLimit: 1000,
      lastUtilization: 0.75,
      handoffGenerated: false,
      windowRevision: 1,
      authorizationEvidence: null,
    };
    const ctx = {
      state,
      core: {
        collectAdvisoryGitFacts: () => ({ branch: "dev", repo: "test", status: "" }),
      },
      warnOnce: () => {},
      ensureState: () => {},
      pressure: {
        awaitConfig: async () => ({ mode: "auto" }),
        observeNativeContext: async () => ({ native: false, reason: "tools-unavailable", availability: "unavailable", warnings: [] }),
      },
      getIntentObservation: () => ({
        latest: null,
        facts: async () => {
          // Simulate a model switch occurring while facts() is awaited.
          state.windowRevision++;
          state.currentTokens = 0;
          state.tokenLimit = 0;
          return { status: "none", records: [] };
        },
      }),
    };
    const { tools } = createExtensionTools(ctx);
    const generate = tools.find((tool) => tool.name === "generate_handoff_prompt");
    const result = await generate.handler({}, {});

    assert.equal(result.resultType, "error");
    assert.match(result.textResultForLlm, /no handoff state was latched/);
    assert.equal(state.handoffGenerated, false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("older force-tier sample aborts when a newer low-usage candidate is still in flight", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    let callNum = 0;
    let enteredFirst;
    let releaseFirst;
    let enteredSecond;
    let releaseSecond;
    const firstEntered = new Promise((resolve) => { enteredFirst = resolve; });
    const firstGate = new Promise((resolve) => { releaseFirst = resolve; });
    const secondEntered = new Promise((resolve) => { enteredSecond = resolve; });
    const secondGate = new Promise((resolve) => { releaseSecond = resolve; });
    let forceTriggered = false;

    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      onTriggerHandoff: () => { forceTriggered = true; },
      getCurrentMetadata: async () => {
        callNum++;
        if (callNum === 1) {
          enteredFirst();
          await firstGate;
        } else if (callNum === 2) {
          enteredSecond();
          await secondGate;
        }
        return { tools: [] };
      },
    });

    const olderForce = emit("session.usage_info", { currentTokens: 850, tokenLimit: 1000, messagesLength: 8 });
    await firstEntered;
    // Start newer low-usage candidate, keeping it IN FLIGHT (uncommitted) while olderForce resumes first!
    const newerLow = emit("session.usage_info", { currentTokens: 3000, tokenLimit: 10000, messagesLength: 9 });
    // Let newerLow pass refreshConfig() and register as latestCandidateSample while still awaiting observeNativeContext().
    await new Promise((resolve) => setTimeout(resolve, 20));
    releaseFirst();
    await olderForce;

    assert.equal(forceTriggered, false, "older force sample must abort while newer candidate is in flight");
    assert.equal(state.forceTriggered, false);
    assert.equal(state.blockMutatingTools, false);

    // Release newerLow if it entered getCurrentMetadata (or cache hit), then await completion.
    releaseSecond();
    await Promise.race([secondEntered, newerLow]);
    await newerLow;
    await emit("session.idle");

    assert.equal(state.currentTokens, 3000);
    assert.equal(state.tokenLimit, 10000);
    assert.equal(sends.length, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("mixed session override thresholds are evaluated against the candidate tokenLimit", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\nthresholds:\n  soft_percent: 55\n  hard_percent: 70\n  force_percent: 79\n");
  try {
    const sessionDir = join(root, ".copilot-home", "session-state", "sess-pm-1");
    mkdirSync(sessionDir, { recursive: true });
    let forceTriggers = 0;
    const { monitor, emit, state } = makeHarness({
      cwd: root,
      nativeTools: false,
      onTriggerHandoff: () => { forceTriggers++; },
    });

    // Establish a 1,000,000-token window and set an operator session override: force_tokens=850,000 (85% of 1M).
    await emit("session.usage_info", { currentTokens: 100_000, tokenLimit: 1_000_000, messagesLength: 2 });
    const applied = await monitor.applyPressureOverride(
      { action: "set", thresholds: { forceTokens: 850_000 } },
      "operator",
    );
    assert.equal(applied.ok, true);

    // Switch to a 200,000-token window where 160,000 is 80% (>= default 79% force):
    // Under stale state.tokenLimit (1,000,000), forceTokens=850,000 would look valid and miss force;
    // against candidate tokenLimit (200,000), 850,000 is valid (> 70% = 140,000) so force does NOT fire prematurely,
    // whereas with soft_tokens=150,000 (> 70% of 200,000 = 140,000), the override is invalid at 200k and falls back to 79%!
    const appliedMixed = await monitor.applyPressureOverride(
      { action: "set", thresholds: { softTokens: 150_000, forceTokens: 850_000 } },
      "operator",
    );
    assert.equal(appliedMixed.ok, true);

    await emit("session.usage_info", { currentTokens: 160_000, tokenLimit: 200_000, messagesLength: 3 });
    await new Promise((resolve) => setTimeout(resolve, 40));

    assert.equal(forceTriggers, 1, "invalid mixed override at candidate 200k limit must fall back to 79% force");
    assert.equal(state.forceTriggered, true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("consecutive switches A -> B -> C preserve A's pre-switch limit against delayed untagged usage", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 10 });

    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });
    await emit("session.model_change", { previousModel: "model-b", newModel: "model-c" });

    // Delayed untagged sample from A (272k) arriving after B -> C must still be rejected.
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 10 });
    await emit("session.idle");
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("conflicting tagged sample is rejected when live model RPC fails or returns unavailable", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    let failRpc = false;
    let rpcModel = { modelId: "model-a", contextTier: "default" };
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => {
        if (failRpc) throw new Error("rpc unavailable");
        return rpcModel;
      },
    });

    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 10 });
    rpcModel = { modelId: "model-b", contextTier: "long_context" };
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b", contextTier: "long_context" });
    await emit("assistant.turn_start", {});

    // Even after a post-switch turn, delayed A-tagged usage must not flip tracking back to A when RPC fails.
    failRpc = true;
    await emit("session.usage_info", { currentTokens: 216_574, tokenLimit: 272_000, messagesLength: 10, model: "model-a" });
    await emit("session.idle");
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("delayed Fusion phase usage after equal-window switch neither clears gate nor emits stale nudge", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: true });
    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 150_000, tokenLimit: 200_000, messagesLength: 10 });
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });

    // Delayed Fusion phase usage from model-a must not clear awaitingPostSwitchAccounting or nudge.
    await emit("assistant.usage", {
      inputTokens: 900,
      maxPromptTokens: 1000,
      model: "phase-model",
      fusion: { fusionId: "f-old", phaseKind: "draft" },
    });
    assert.equal(sends.length, 0);
    assert.equal(state.fusionPhaseUsage, null);

    // Delayed untagged model-a usage_info must STILL be rejected because the gate was not cleared!
    await emit("session.usage_info", { currentTokens: 150_000, tokenLimit: 200_000, messagesLength: 10 });
    await emit("session.idle");
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);

    // Once a post-switch turn begins, Fusion phase usage is evaluated normally.
    await emit("assistant.turn_start", {});
    await emit("assistant.usage", {
      inputTokens: 900,
      maxPromptTokens: 1000,
      model: "phase-model",
      fusion: { fusionId: "f-new", phaseKind: "draft" },
    });
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /new_context/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("first tools_updated establishing an unseeded model invalidates prior unknown-provenance usage", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });
    // Lifecycle seeding missed and no model RPC: untagged usage arrives with activeModel === null.
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });
    // First tools_updated reveals model-b; must invalidate unknown-provenance usage and NOT replay it.
    await emit("session.tools_updated", { model: "model-b" });
    await new Promise((resolve) => setTimeout(resolve, 75));
    await emit("session.idle");

    assert.equal(sends.length, 0, "unseeded tools_updated must not replay unknown-provenance usage");
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("post-switch gate requires freshness for every changed provenance field (partial tags and old-tier assistant.usage)", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });
    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    // Same-model tier switch: default -> long_context.
    await emit("session.model_change", {
      previousModel: "model-a",
      newModel: "model-a",
      previousContextTier: "default",
      contextTier: "long_context",
    });

    // Delayed usage tagged ONLY with the unchanged model must stay gated.
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5, model: "model-a" });
    // Delayed assistant.usage with unchanged model and explicitly old tier must NOT clear the gate.
    await emit("assistant.usage", { model: "model-a", contextTier: "default", inputTokens: 750 });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });
    await emit("session.idle");
    assert.equal(sends.length, 0, "model-only tag and old-tier assistant.usage must not bypass tier-switch gate");
    assert.equal(state.tokenLimit, 0);

    // Matching tier tag satisfies the tier-switch gate.
    await emit("session.usage_info", { currentTokens: 300, tokenLimit: 1000, messagesLength: 6, contextTier: "long_context" });
    assert.equal(state.currentTokens, 300);

    // Now switch model with unchanged tier: model-a long_context -> model-b long_context.
    await emit("session.model_change", {
      previousModel: "model-a",
      newModel: "model-b",
      contextTier: "long_context",
    });
    // Delayed usage tagged ONLY with the unchanged tier must stay gated.
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 7, contextTier: "long_context" });
    await emit("session.idle");
    assert.equal(sends.length, 0, "tier-only tag must not bypass model-switch gate");
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("session.idle does not emit stale hard nudge while a newer low-usage candidate awaits model.getCurrent()", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    let holdSecondModelRpc = false;
    let secondRpcEntered;
    let releaseSecondRpc;
    const enteredPromise = new Promise((resolve) => { secondRpcEntered = resolve; });
    const releasePromise = new Promise((resolve) => { releaseSecondRpc = resolve; });

    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => {
        if (holdSecondModelRpc) {
          holdSecondModelRpc = false;
          secondRpcEntered();
          await releasePromise;
        }
        return { modelId: "model-a", contextTier: "default" };
      },
    });

    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    // Commit a 75% sample that queues pendingNudge = "hard".
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    // Start a newer 35% candidate and hold its model.getCurrent() RPC open.
    holdSecondModelRpc = true;
    const newerLow = emit("session.usage_info", { currentTokens: 350, tokenLimit: 1000, messagesLength: 6 });
    await enteredPromise;

    // Fire session.idle while newerLow is still uncommitted: must NOT emit stale 75% nudge!
    await emit("session.idle");
    assert.equal(sends.length, 0, "idle must not emit stale hard nudge while newer candidate awaits RPC");

    releaseSecondRpc();
    await newerLow;
    await emit("session.idle");
    assert.equal(sends.length, 0, "after newer 35% candidate commits, stale hard nudge is dropped");
    assert.equal(state.currentTokens, 350);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("model switch while a different-limit candidate awaits validation blocks both committed and candidate limits", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    let holdSecond = false;
    let enteredSecond;
    let releaseSecond;
    const secondEntered = new Promise((resolve) => { enteredSecond = resolve; });
    const secondGate = new Promise((resolve) => { releaseSecond = resolve; });

    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => {
        if (holdSecond) {
          holdSecond = false;
          enteredSecond();
          await secondGate;
        }
        return { modelId: "model-a", contextTier: "default" };
      },
    });

    await emit("session.start", { selectedModel: "model-a" });
    // Committed limit: 1000.
    await emit("session.usage_info", { currentTokens: 300, tokenLimit: 1000, messagesLength: 2 });

    // Start an in-flight candidate with a different limit (2000) and switch models before it commits.
    holdSecond = true;
    const inflight = emit("session.usage_info", { currentTokens: 1600, tokenLimit: 2000, messagesLength: 3 });
    await secondEntered;
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });
    releaseSecond();
    await inflight;

    // Delayed untagged samples with EITHER the committed limit (1000) OR the discarded candidate limit (2000) stay blocked.
    await emit("session.usage_info", { currentTokens: 800, tokenLimit: 1000, messagesLength: 3 });
    await emit("session.usage_info", { currentTokens: 1600, tokenLimit: 2000, messagesLength: 3 });
    await emit("session.idle");
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("silent RPC tier or model switch rejects delayed samples carrying only the unchanged partial tag", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    let rpcModel = { modelId: "model-a", contextTier: "default" };
    let forceTriggers = 0;
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => rpcModel,
      onTriggerHandoff: () => { forceTriggers++; },
    });

    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    await emit("session.usage_info", { currentTokens: 400, tokenLimit: 1000, messagesLength: 3 });

    // Silent tier switch (default -> long_context) discovered only via live RPC.
    rpcModel = { modelId: "model-a", contextTier: "long_context" };
    // Delayed high-pressure sample tagged ONLY with unchanged model-a and old 1000 limit must be rejected.
    await emit("session.usage_info", { currentTokens: 850, tokenLimit: 1000, messagesLength: 4, model: "model-a" });
    await emit("session.idle");
    assert.equal(forceTriggers, 0);
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);

    // Establish fresh long_context accounting, then test silent model switch with tier-only delayed tag.
    await emit("session.usage_info", { currentTokens: 400, tokenLimit: 2000, messagesLength: 5, model: "model-a", contextTier: "long_context" });
    rpcModel = { modelId: "model-b", contextTier: "long_context" };
    await emit("session.usage_info", { currentTokens: 1700, tokenLimit: 2000, messagesLength: 6, contextTier: "long_context" });
    await emit("session.idle");
    assert.equal(forceTriggers, 0);
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("session.resume with a different model invalidates previous accounting even without model RPC", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const sessionDir = join(root, ".copilot-home", "session-state", "sess-pm-1");
    mkdirSync(sessionDir, { recursive: true });
    const { emit, state, sends } = makeHarness({ cwd: root, nativeTools: false });

    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    await emit("session.resume", { selectedModel: "model-b" });
    await emit("session.idle");

    assert.equal(sends.length, 0, "resume onto different model must drop previous model's queued nudge");
    assert.equal(state.tokenLimit, 0);
    const sidecar = JSON.parse(readFileSync(join(sessionDir, "context.json"), "utf-8"));
    assert.equal(sidecar.utilizationPct, null);
    assert.equal(sidecar.tokenLimit, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("model switch before first usage sample (tokenLimit: 0) still gates delayed untagged old-model usage", async () => {
  const { root } = makeRepo("mode: auto\nnative_pressure: nudge\n");
  try {
    let forceTriggers = 0;
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      onTriggerHandoff: () => { forceTriggers++; },
    });
    // Start with unknown tokenLimit (0) before any usage sample arrives.
    state.tokenLimit = 0;

    await emit("session.start", { selectedModel: "model-a" });
    await emit("session.model_change", { previousModel: "model-a", newModel: "model-b" });

    // Delayed untagged high-usage sample from model-a must NOT trigger force or nudges.
    await emit("session.usage_info", { currentTokens: 850, tokenLimit: 1000, messagesLength: 5 });
    await emit("session.idle");
    assert.equal(forceTriggers, 0);
    assert.equal(state.forceTriggered, false);
    assert.equal(sends.length, 0);
    assert.equal(state.tokenLimit, 0);

    // Once a post-switch turn starts on model-b, fresh untagged usage is accepted normally.
    await emit("assistant.turn_start", {});
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 6 });
    await emit("session.idle");
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /75% \(750 \/ 1,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("delayed A-tagged sample after silent switch to B reconciles live model, clears context.json, and unblocks idle", async () => {
  const { root } = makeRepo("mode: manual-only\nnative_pressure: nudge\n");
  try {
    const sessionDir = join(root, ".copilot-home", "session-state", "sess-pm-1");
    mkdirSync(sessionDir, { recursive: true });
    let rpcModel = { modelId: "model-a", contextTier: "default" };
    const { emit, state, sends } = makeHarness({
      cwd: root,
      nativeTools: false,
      getCurrentModel: async () => rpcModel,
    });

    await emit("session.start", { selectedModel: "model-a", contextTier: "default" });
    await emit("session.usage_info", { currentTokens: 750, tokenLimit: 1000, messagesLength: 5 });

    // Silent switch to model-b, followed by a delayed A-tagged usage sample.
    rpcModel = { modelId: "model-b", contextTier: "default" };
    await emit("session.usage_info", { currentTokens: 760, tokenLimit: 1000, messagesLength: 5, model: "model-a" });

    assert.equal(state.tokenLimit, 0, "stale A accounting must be cleared when RPC confirms B");
    assert.equal(state.currentTokens, 0);
    const sidecar = JSON.parse(readFileSync(join(sessionDir, "context.json"), "utf-8"));
    assert.equal(sidecar.utilizationPct, null);
    assert.equal(sidecar.tokenLimit, 0);

    await emit("session.idle");
    assert.equal(sends.length, 0);

    // Fresh model-b usage must commit and deliver cleanly on subsequent idle (not wedged on rejected candidate).
    await emit("session.usage_info", { currentTokens: 1500, tokenLimit: 2000, messagesLength: 6, model: "model-b" });
    await emit("session.idle");
    assert.equal(sends.length, 1);
    assert.match(sends[0].prompt, /75% \(1,500 \/ 2,000 tokens\)/);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
