// Context Handoff Extension for Copilot CLI
//
// Thin policy entrypoint: installs crash diagnostics, joins the SDK session
// with zero blocking load-time I/O, and wires focused single-responsibility
// modules for tools, slash commands, pressure monitoring, ephemeral turn-1
// seed-arrival observation, and durable intent continuity.

import { existsSync } from "node:fs";
import * as core from "./handoff-core.mjs";
import { createEmergencyLog, installEmergencyDiagnostics } from "./crash-diagnostics.mjs";
import { createExtensionCommands } from "./extension-commands.mjs";
import { createExtensionTools } from "./extension-tools.mjs";
import { readCanonicalGoal, resolveIntentCwd } from "./intent-goal.mjs";
import { registerIntentObservation } from "./intent-observation.mjs";
import { createPressureMonitor } from "./pressure-monitor.mjs";
import { registerSeedArrivalObservation } from "./seed-arrival.mjs";
import { createWarningDeduplicator } from "./warning-dedup.mjs";
import { acquireGenerationLease } from "./generation-lease.mjs";

const { loadExtensionSdk } = await import(
  existsSync(new URL("./sdk-compat.mjs", import.meta.url))
    ? new URL("./sdk-compat.mjs", import.meta.url).href
    : new URL("../../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/sdk-compat.mjs", import.meta.url).href
);
const { joinSession, approveAll } = await loadExtensionSdk();

const emergencyLog = createEmergencyLog();
const emergencyDiagnostics = installEmergencyDiagnostics(emergencyLog);

const state = {
  sessionId: null,
  cwd: null,
  turnCount: 0,
  firstUserPrompt: null,
  filesModified: new Map(),
  toolInvocations: [],
  currentTokens: 0,
  tokenLimit: 0,
  conversationTokens: 0,
  systemTokens: 0,
  toolDefinitionsTokens: 0,
  messagesLength: 0,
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

let activeSession = null;
let intentObservation = null;

function log(message, options) {
  if (!activeSession) return;
  try {
    activeSession.log(message, options);
  } catch {
    // Best-effort log sink.
  }
}

const warnings = createWarningDeduplicator(log);

let pressure;
const ctx = {
  state,
  core,
  log,
  warnOnce: (key, message, options) => warnings.warnOnce(key, message, options),
  clearWarnings: (key) => warnings.clear(key),
  getSession: () => activeSession,
  getIntentObservation: () => intentObservation,
  get pressure() {
    return pressure;
  },
  ensureState(invocation) {
    if (!state.sessionId && invocation?.sessionId) {
      state.sessionId = invocation.sessionId;
    }
    if (!state.cwd) {
      state.cwd = process.cwd();
    }
    intentObservation?.resolveScope();
    if (pressure.getConfigStartDir() !== state.cwd) {
      pressure.bindConfig(state.cwd);
    }
  },
};

const { tools, collectHandoffData } = createExtensionTools(ctx);
const commands = createExtensionCommands(ctx);

pressure = createPressureMonitor({
  state,
  core,
  approveAll,
  warnOnce: ctx.warnOnce,
  clearWarnings: ctx.clearWarnings,
  getSession: ctx.getSession,
  getIntentObservation: ctx.getIntentObservation,
  collectHandoffData,
});

const session = await joinSession({
  onPermissionRequest: pressure.onPermissionRequest,
  tools,
  commands,
});
emergencyDiagnostics.markReady();
activeSession = session;
void acquireGenerationLease({ plugin: "context-handoff" });

state.sessionId = session.sessionId ?? state.sessionId ?? null;
state.cwd = state.cwd || process.cwd();
state.cwd = resolveIntentCwd(state.cwd, state.sessionId, core.runCli);
if (pressure.getConfigStartDir() !== state.cwd) {
  pressure.bindConfig(state.cwd);
}
state.turnCount = 0;

const seedArrivalObservation = registerSeedArrivalObservation(session, state);
intentObservation = registerIntentObservation(session, state, {
  readGoal: (cwd) => readCanonicalGoal(cwd, core.runCli),
  resolveCwd: (cwd, sid) => resolveIntentCwd(cwd, sid, core.runCli),
  allowAutomaticReplay: async () => (await pressure.refreshConfig()).mode !== "off",
});

session.on("session.shutdown", () => {
  void seedArrivalObservation.dispose();
  void intentObservation.dispose();
});

const pendingToolArgs = new Map();
const SKIP_TRACKED_TOOLS = new Set([
  "view", "glob", "grep", "report_intent", "sql", "session_store_sql",
]);

session.on("tool.execution_start", (event) => {
  if (event.agentId) return;
  const d = event.data;
  if (!d?.toolCallId) return;
  pendingToolArgs.set(d.toolCallId, {
    toolName: d.toolName,
    arguments: d.arguments || {},
  });
  if (pendingToolArgs.size > 200) {
    pendingToolArgs.delete(pendingToolArgs.keys().next().value);
  }
});

session.on("tool.execution_complete", (event) => {
  if (event.agentId) return;
  const d = event.data;
  const pend = d?.toolCallId ? pendingToolArgs.get(d.toolCallId) : null;
  if (d?.toolCallId) pendingToolArgs.delete(d.toolCallId);
  if (!d?.success) return;

  const toolName = pend?.toolName || d.toolDescription?.name;
  const toolArgs = pend?.arguments || {};
  if (!toolName) return;

  if ((toolName === "edit" || toolName === "create") && toolArgs?.path) {
    state.filesModified.set(toolArgs.path, {
      tool: toolName,
      turnIndex: state.turnCount,
    });
  }

  if (!SKIP_TRACKED_TOOLS.has(toolName)) {
    const summary = toolName === "edit" || toolName === "create"
      ? toolArgs?.path || ""
      : toolName === "powershell" || toolName === "bash"
        ? String(toolArgs?.description || toolArgs?.command || "").slice(0, 80)
        : toolName === "task"
          ? `${toolArgs?.agent_type || ""}: ${(toolArgs?.description || "").slice(0, 60)}`
          : JSON.stringify(toolArgs || {}).slice(0, 80);

    state.toolInvocations.push({ tool: toolName, turn: state.turnCount, summary });
    if (state.toolInvocations.length > 50) {
      state.toolInvocations = state.toolInvocations.slice(-30);
    }
  }
});

pressure.attach(session);
