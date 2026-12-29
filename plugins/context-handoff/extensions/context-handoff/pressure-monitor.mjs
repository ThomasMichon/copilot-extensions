// Real-time context utilization monitoring, native-first deferral, multi-model
// phase pressure, live config reload, per-session overrides, and force-tier
// auto-handoff — with strict per-window warning deduplication.

import { existsSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import {
  contextHandoffConfigPathsAsync,
  defaultConfig,
  loadContextHandoffConfigAsync,
} from "./config.mjs";
import {
  createEventLogProbe,
  eventLogPath,
  formatEventLogStatus,
} from "./event-log-pressure.mjs";
import {
  FORCE_TIER_DENY_FEEDBACK,
  isReadOnlyPermissionRequest,
} from "./force-tier.mjs";
import {
  describeFusionPhaseUsage,
  fusionNewContextPrompt,
  fusionPhaseUsage,
  fusionPressureDecision,
} from "./fusion-pressure.mjs";
import { formatHandoffMarkdown } from "./handoff-markdown.mjs";
import {
  ACTOR_OPERATOR,
  applyOverrideRequest,
  createConfigReloader,
  describeThresholds,
  effectiveThresholds,
  overrideActive,
  readOverride,
  sessionOverridePath,
  writeOverride,
} from "./live-control.mjs";
import {
  automaticHandoffEnabled,
  automaticPressureHandlingEnabled,
} from "./mode.mjs";
import { createNativeContextObserver, nativePressurePrompt } from "./native-context.mjs";
import { nativePressureDeferred } from "./native-pressure.mjs";
import {
  contextPressure,
  formatConfiguredThreshold,
  formatContextUsage,
  validateThresholds,
} from "./thresholds.mjs";

const FORCE_TIER_SYNC_ARM_TIMEOUT_MS = 15000;
const FORCE_TIER_SYNC_START_GRACE_MS = 2000;
const MODEL_RPC_TIMEOUT_MS = 1000;
const INVALID_CONFIG_PREFIX = /^Invalid context-handoff config; using defaults \([^)]*\): /;
const MANUAL_ONLY_PRESSURE_GUIDANCE =
  "Save durable state or write a checkpoint if helpful, then keep working in the same session. " +
  "Mode manual-only does not start a successor; host auto-compaction at ~80% remains the fallback.";

function cleanString(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  return trimmed ? trimmed : null;
}

function isSubagentEvent(event) {
  if (!event || typeof event !== "object") return false;
  if (cleanString(event.agentId) !== null) return true;
  const d = event.data;
  if (!d || typeof d !== "object") return false;
  return Boolean(
    cleanString(d.agentId) ||
    cleanString(d.subagentId) ||
    cleanString(d.parentToolCallId),
  );
}

function extractEventModel(data) {
  if (!data || typeof data !== "object") return null;
  return cleanString(data.newModel) ??
    cleanString(data.selectedModel) ??
    cleanString(data.modelId) ??
    cleanString(data.model);
}

function extractEventContextTier(data) {
  if (!data || typeof data !== "object") return null;
  return cleanString(data.newContextTier) ?? cleanString(data.contextTier);
}

function extractPreviousModel(data) {
  if (!data || typeof data !== "object") return null;
  return cleanString(data.previousModel);
}

function extractPreviousContextTier(data) {
  if (!data || typeof data !== "object") return null;
  return cleanString(data.previousContextTier);
}

function liveModelDiffersFrom(liveModel, expectedModel, expectedTier) {
  if (!liveModel) return false;
  const modelMismatch = Boolean(liveModel.modelId && expectedModel && liveModel.modelId !== expectedModel);
  const tierMismatch = Boolean(liveModel.contextTier && expectedTier && liveModel.contextTier !== expectedTier);
  return modelMismatch || tierMismatch;
}

export function createPressureMonitor({
  state,
  core,
  approveAll,
  warnOnce,
  clearWarnings,
  getSession,
  getIntentObservation,
  collectHandoffData,
}) {
  const SESSION_STATE_ROOT = join(core.copilotHome(), "session-state");
  const eventLogProbe = createEventLogProbe();

  let handoffConfig = defaultConfig();
  let configReloader = null;
  let configStartDir = null;
  let configGeneration = 0;
  let configRefreshInFlight = null;
  let handoffConfigPromise = Promise.resolve(handoffConfig);

  let sessionOverride = null;
  let sessionOverrideFor = null;
  let liveSettingsRevision = 0;

  let nativeObserver = null;
  let nativeDeferralNoticeShown = false;
  let pendingNudge = null;
  let softDelivered = false;
  let hardDelivered = false;
  let latestCandidateSample = null;
  let latestAcceptedSample = null;
  let nextSampleId = 0;
  let committedSampleId = 0;
  let activeModel = null;
  let activeContextTier = null;
  let awaitingPostSwitchAccounting = null;
  let usageRetryTimer = null;
  let fusionNudgeAttempt = null;

  function log(message, options) {
    const session = getSession();
    if (!session) return;
    try {
      session.log(message, options);
    } catch {
      // Best-effort log sink.
    }
  }

  function bindConfig(startDir) {
    configStartDir = startDir;
    const generation = ++configGeneration;
    configReloader = null;
    handoffConfigPromise = (async () => {
      let reloader = null;
      try {
        reloader = createConfigReloader({
          paths: await contextHandoffConfigPathsAsync(startDir),
          load: () => loadContextHandoffConfigAsync(startDir),
        });
        await reloader.prime();
      } catch {
        reloader = null;
      }
      const resolved = await loadContextHandoffConfigAsync(startDir);
      if (generation !== configGeneration) return handoffConfig;
      handoffConfig = resolved;
      configReloader = reloader;
      return resolved;
    })();
    return handoffConfigPromise;
  }

  // Non-blocking initial load (never awaited before joinSession).
  bindConfig(process.cwd());

  function knownTokenLimit() {
    return state.tokenLimit > 0 ? state.tokenLimit : null;
  }

  function currentOverride() {
    const sid = state.sessionId ?? null;
    if (!sessionOverride || sessionOverrideFor !== sid) {
      sessionOverrideFor = sid;
      sessionOverride = readOverride(sessionOverridePath(SESSION_STATE_ROOT, sid));
    }
    return sessionOverride;
  }

  function currentEffectiveThresholds(tokenLimit = knownTokenLimit()) {
    const effective = effectiveThresholds(
      handoffConfig.thresholds,
      currentOverride(),
      tokenLimit,
    );
    if (effective.warning) {
      warnOnce(`override-warning:${effective.warning}`, `[Context Handoff] ${effective.warning}`);
    }
    return effective.thresholds;
  }

  async function currentEventLogSize({ fresh = false } = {}) {
    return eventLogProbe.size(eventLogPath(SESSION_STATE_ROOT, state.sessionId), { fresh });
  }

  function persistState() {
    try {
      const sid = state.sessionId;
      if (!sid) return;
      const dir = join(core.copilotHome(), "session-state", sid);
      if (!existsSync(dir)) return;
      const pct = state.tokenLimit > 0 ? Math.round(state.lastUtilization * 100) : null;
      writeFileSync(
        join(dir, "context.json"),
        JSON.stringify({
          sessionId: sid,
          currentTokens: state.currentTokens,
          tokenLimit: state.tokenLimit,
          utilizationPct: pct,
          conversationTokens: state.conversationTokens,
          systemTokens: state.systemTokens,
          toolDefinitionsTokens: state.toolDefinitionsTokens,
          turnCount: state.turnCount,
          updatedAt: new Date().toISOString(),
        }),
        "utf-8",
      );
    } catch {
      // Best-effort sidecar; picker omits context% when absent.
    }
  }

  async function observeNativeContext(fresh = false) {
    const revision = state.windowRevision;
    const observation = await nativeObserver.observe(state.cwd || process.cwd(), { fresh });
    if (revision !== state.windowRevision) return observation;
    if (
      state.nativeContext &&
      state.nativeContext.native !== observation.native &&
      !state.forceTriggered &&
      !state.handoffGenerated
    ) {
      state.softReminderSent = false;
      state.hardReminderSent = false;
      state.softLogShown = false;
      state.hardLogShown = false;
    }
    state.nativeContext = observation;
    for (const warning of observation.warnings) {
      warnOnce(`native:${revision}:${warning}`, `[Context Handoff] ${warning}`);
    }
    if (observation.native) state.blockMutatingTools = false;
    return observation;
  }

  function evaluatePressure(currentTokens, tokenLimit, { warn = false } = {}) {
    const candidateLimit = Number.isFinite(tokenLimit) && tokenLimit > 0 ? tokenLimit : null;
    try {
      return contextPressure(currentTokens, tokenLimit, currentEffectiveThresholds(candidateLimit));
    } catch (error) {
      if (warn) {
        const message = error instanceof Error ? error.message : String(error);
        warnOnce(
          "invalid-thresholds",
          "[Context Handoff] Invalid configured or session-override thresholds for this " +
          `token window; using defaults for automatic pressure handling instead: ${message}`,
        );
      }
      return contextPressure(currentTokens, tokenLimit);
    }
  }

  async function readCurrentModelSnapshot() {
    const session = getSession();
    const getCurrent = session?.rpc?.model?.getCurrent;
    if (typeof getCurrent !== "function") return null;
    let timer;
    try {
      const result = await Promise.race([
        Promise.resolve().then(() => getCurrent.call(session.rpc.model)),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("model-observation-timeout")), MODEL_RPC_TIMEOUT_MS);
        }),
      ]);
      if (!result || typeof result !== "object") return null;
      const modelId = cleanString(result.modelId) ?? cleanString(result.model);
      const contextTier = cleanString(result.contextTier);
      if (!modelId && !contextTier) return null;
      return { modelId, contextTier };
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
    }
  }

  function hasRecordedUsage() {
    return Boolean(
      latestCandidateSample ||
      latestAcceptedSample ||
      pendingNudge ||
      state.tokenLimit > 0 ||
      state.currentTokens > 0,
    );
  }

  function matchesPostSwitchFreshness(eventModel, eventTier) {
    if (!awaitingPostSwitchAccounting) return true;
    if (eventModel && activeModel && eventModel !== activeModel) return false;
    if (eventTier && activeContextTier && eventTier !== activeContextTier) return false;
    const { changedModel, changedTier } = awaitingPostSwitchAccounting;
    if (changedModel && (!eventModel || (activeModel && eventModel !== activeModel))) return false;
    if (changedTier && (!eventTier || (activeContextTier && eventTier !== activeContextTier))) return false;
    return Boolean(eventModel || eventTier);
  }

  function invalidateUsageForModelSwitch(nextModel, nextTier, { modelChanged = null, tierChanged = null } = {}) {
    const resolvedModelChanged = modelChanged ?? Boolean(nextModel && nextModel !== activeModel);
    const resolvedTierChanged = tierChanged ?? Boolean(nextTier && nextTier !== activeContextTier);
    const previousLimits = new Set(awaitingPostSwitchAccounting?.previousTokenLimits ?? []);
    if (state.tokenLimit > 0) previousLimits.add(state.tokenLimit);
    if (latestCandidateSample?.event?.data?.tokenLimit > 0) {
      previousLimits.add(latestCandidateSample.event.data.tokenLimit);
    }
    const nextChangedModel = Boolean(awaitingPostSwitchAccounting?.changedModel || resolvedModelChanged);
    const nextChangedTier = Boolean(awaitingPostSwitchAccounting?.changedTier || resolvedTierChanged);
    if (nextModel) activeModel = nextModel;
    if (nextTier) {
      activeContextTier = nextTier;
    } else if (resolvedModelChanged) {
      activeContextTier = null;
    }

    state.windowRevision++;
    committedSampleId = ++nextSampleId;
    latestCandidateSample = null;
    latestAcceptedSample = null;
    clearTimeout(usageRetryTimer);
    usageRetryTimer = null;
    pendingNudge = null;
    awaitingPostSwitchAccounting = {
      previousTokenLimits: previousLimits,
      changedModel: nextChangedModel || !nextChangedTier,
      changedTier: nextChangedTier,
    };

    if (!state.handoffGenerated && !state.forceTriggered) {
      state.softReminderSent = false;
      state.hardReminderSent = false;
      state.softLogShown = false;
      state.hardLogShown = false;
      softDelivered = false;
      hardDelivered = false;
    }

    state.currentTokens = 0;
    state.tokenLimit = 0;
    state.conversationTokens = 0;
    state.systemTokens = 0;
    state.toolDefinitionsTokens = 0;
    state.messagesLength = 0;
    state.lastUtilization = 0;
    state.nativeContext = null;
    state.fusionPhaseUsage = null;
    state.fusionNudgeSent = false;
    fusionNudgeAttempt = null;
    clearWarnings();
    nativeObserver?.invalidate();
    persistState();
  }

  function applyModelTransition({
    nextModel = null,
    nextTier = null,
    previousModel = null,
    previousTier = null,
    explicitSwitch = false,
  }) {
    const modelChanged = activeModel !== null
      ? Boolean(nextModel && nextModel !== activeModel)
      : Boolean(
        nextModel && (
          (previousModel && nextModel !== previousModel) ||
          (!previousModel && explicitSwitch && hasRecordedUsage())
        ),
      );
    const tierChanged = activeContextTier !== null
      ? Boolean(nextTier && nextTier !== activeContextTier)
      : Boolean(
        nextTier && (
          (previousTier && nextTier !== previousTier) ||
          (!previousTier && explicitSwitch && hasRecordedUsage() && (!activeModel || nextTier !== "default"))
        ),
      );

    if (modelChanged || tierChanged) {
      invalidateUsageForModelSwitch(nextModel, nextTier, { modelChanged, tierChanged });
      return true;
    }

    if (nextModel && !activeModel) activeModel = nextModel;
    if (nextTier && !activeContextTier) activeContextTier = nextTier;
    return false;
  }

  function rearmReminder(level, { logs = false } = {}) {
    if (level === "hard") {
      state.hardReminderSent = false;
      if (logs) state.hardLogShown = false;
    }
    state.softReminderSent = false;
    if (logs) state.softLogShown = false;
  }

  function dropPendingNudge() {
    if (!pendingNudge) return;
    if (pendingNudge === "hard") {
      state.hardReminderSent = false;
      if (!softDelivered) state.softReminderSent = false;
    } else if (!softDelivered) {
      state.softReminderSent = false;
    }
    pendingNudge = null;
  }

  function revalidatePendingNudge() {
    if (!pendingNudge) return;
    if (!automaticPressureHandlingEnabled(handoffConfig.mode) || currentOverride().paused) {
      dropPendingNudge();
      return;
    }
    const pressure = evaluatePressure(state.currentTokens, state.tokenLimit);
    if (pendingNudge === "hard" && !pressure.hard) {
      state.hardReminderSent = false;
      state.hardLogShown = false;
      if (pressure.soft && !softDelivered) {
        pendingNudge = "soft";
      } else {
        if (!pressure.soft) {
          rearmReminder("soft", { logs: true });
          softDelivered = false;
        }
        pendingNudge = null;
      }
      return;
    }
    if (pendingNudge === "soft" && !pressure.soft) {
      rearmReminder("soft", { logs: true });
      softDelivered = false;
      pendingNudge = null;
    }
  }

  function rearmTiersAboveUsage() {
    if (state.handoffGenerated) return;
    const pressure = evaluatePressure(state.currentTokens, state.tokenLimit);
    if (!pressure.soft) {
      state.softReminderSent = false;
      state.softLogShown = false;
      softDelivered = false;
    }
    if (!pressure.hard) {
      state.hardReminderSent = false;
      state.hardLogShown = false;
      hardDelivered = false;
    }
  }

  function deferNativePressure() {
    dropPendingNudge();
    if (nativeDeferralNoticeShown) return;
    nativeDeferralNoticeShown = true;
    log(
      "[Context Handoff] Native context management is selected; automatic " +
      "context-pressure nudges are deferred to the host (native_pressure: defer), " +
      "except the multi-model phase new_context nudge. Manual handoff tools remain available.",
    );
  }

  function retryLatestUsage() {
    if (usageRetryTimer || !latestCandidateSample) return;
    usageRetryTimer = setTimeout(() => {
      usageRetryTimer = null;
      const sample = latestCandidateSample;
      if (!sample) return;
      handleUsage(sample.event, { retrySample: sample }).catch((error) =>
        warnOnce("usage-reeval-failed", `[Context Handoff] Usage re-evaluation failed: ${error.message}`));
    }, 50);
  }

  async function refreshConfig() {
    const cwd = state.cwd || process.cwd();
    if (configStartDir !== cwd) bindConfig(cwd);
    await handoffConfigPromise;
    if (!configReloader) return handoffConfig;
    if (!configRefreshInFlight) {
      configRefreshInFlight = (async () => {
        const generation = configGeneration;
        const reloader = configReloader;
        try {
          const result = await reloader.refresh();
          if (generation !== configGeneration) return;
          let liveWindowError = null;
          if (result.changed) {
            try {
              validateThresholds(result.config.thresholds, "edited config", knownTokenLimit());
            } catch (error) {
              liveWindowError = error.message;
            }
          }
          if (result.changed && !liveWindowError) {
            handoffConfig = result.config;
            liveSettingsRevision++;
            clearWarnings();
            log(
              `[Context Handoff] Reloaded config from ${result.config.configPath ?? "defaults"}: ` +
              `mode ${result.config.mode}, native_pressure ${result.config.nativePressure}, ` +
              `thresholds ${describeThresholds(result.config.thresholds)}.`,
            );
            rearmTiersAboveUsage();
            revalidatePendingNudge();
            retryLatestUsage();
          } else if (liveWindowError || result.warning) {
            const detail = (liveWindowError ?? result.warning).replace(INVALID_CONFIG_PREFIX, "");
            warnOnce(
              `invalid-config-edit:${detail}`,
              `[Context Handoff] Ignoring the edited context-handoff config and keeping the previous settings: ${detail}`,
            );
          }
        } catch (error) {
          warnOnce("config-reload-failed", `[Context Handoff] Config reload failed: ${error.message}`);
        } finally {
          configRefreshInFlight = null;
        }
      })();
    }
    await configRefreshInFlight;
    return handoffConfig;
  }

  function automaticHandlingStatus(override, by) {
    if (override.paused) return `PAUSED for this session${by}`;
    if (!automaticPressureHandlingEnabled(handoffConfig.mode)) return "disabled by config (mode: off)";
    if (state.nativeContext && nativePressureDeferred(state.nativeContext, handoffConfig.nativePressure)) {
      return "deferred to the host (native context selected; native_pressure: defer)";
    }
    return "active";
  }

  function pressureStatusText(eventLogSize) {
    const override = currentOverride();
    const usage = formatContextUsage(state.currentTokens, state.tokenLimit);
    const by = override.updatedBy ? ` (set by the ${override.updatedBy})` : "";
    const lines = [
      "Context-handoff pressure control:",
      `- Config: ${handoffConfig.configPath ?? "built-in defaults"} ` +
        `(mode ${handoffConfig.mode}, native_pressure ${handoffConfig.nativePressure}); ` +
        "edits reload automatically.",
      `- Config thresholds: ${describeThresholds(handoffConfig.thresholds)}.`,
      `- Effective thresholds: ${describeThresholds(currentEffectiveThresholds())}` +
        (override.thresholds ? ` (session override${by})` : "") + ".",
      `- Automatic pressure handling: ${automaticHandlingStatus(override, by)}.`,
      `- Context: ${usage.utilization} (${usage.tokens}).`,
    ];
    if (state.fusionPhaseUsage) {
      const phase = describeFusionPhaseUsage(state.fusionPhaseUsage);
      lines.push(
        `- Latest multi-model phase: ${phase.percent} (${phase.tokens}` +
        `${phase.via ? `; ${phase.via}` : ""}); new_context nudge ` +
        `${state.fusionNudgeSent ? "sent" : "not sent"} this window.`,
      );
    }
    if (eventLogSize !== undefined) lines.push(formatEventLogStatus(eventLogSize));
    if (overrideActive(override)) {
      lines.push("- The override applies to this session only; `/handoff-pressure clear` removes it.");
    }
    return lines.join("\n");
  }

  async function applyPressureOverride(request, actor) {
    await refreshConfig();
    const current = currentOverride();
    const result = applyOverrideRequest(current, request, {
      actor,
      configThresholds: handoffConfig.thresholds,
      tokenLimit: knownTokenLimit(),
    });
    if (!result.ok) return { ok: false, text: result.message };
    const action = String(request.action).toLowerCase();
    if (action === "status") {
      return { ok: true, text: pressureStatusText(await currentEventLogSize({ fresh: true })) };
    }

    sessionOverride = result.override;
    sessionOverrideFor = state.sessionId ?? null;
    liveSettingsRevision++;
    const persisted = writeOverride(
      sessionOverridePath(SESSION_STATE_ROOT, state.sessionId),
      result.override,
    );
    clearWarnings();
    if (result.override.paused) {
      dropPendingNudge();
      if (actor === ACTOR_OPERATOR) state.blockMutatingTools = false;
    }
    if ((action === "set" || action === "clear") && !state.handoffGenerated) {
      rearmTiersAboveUsage();
    }
    revalidatePendingNudge();
    retryLatestUsage();
    const note = persisted ? "" : "\n- Note: kept in memory only (session folder unavailable).";
    return { ok: true, text: `${pressureStatusText(await currentEventLogSize())}${note}` };
  }

  async function onPermissionRequest(request, invocation) {
    if (state.blockMutatingTools && nativeObserver) await observeNativeContext(true);
    if (state.blockMutatingTools && !isReadOnlyPermissionRequest(request)) {
      return { kind: "reject", feedback: FORCE_TIER_DENY_FEEDBACK };
    }
    return approveAll(request, invocation);
  }

  async function autoForceHandoff(sid, cwd) {
    const session = getSession();
    let markdown;
    try {
      const { data } = collectHandoffData(sid);
      data.intentContinuity = getIntentObservation().emergencyFacts(cwd);
      markdown = formatHandoffMarkdown(data, null);
    } catch (error) {
      log(
        `[Context Handoff] Force-tier auto-draft failed: ${error.message}. ` +
        "No handoff was stored; manual continuation is required.",
        { level: "error" },
      );
      return;
    }
    let result;
    try {
      result = await core.triggerHandoff({
        promptText: markdown,
        sid,
        cwd,
        title: "Force-threshold auto-handoff",
        mode: handoffConfig.mode,
        afterStore: () => {
          core.attemptWorktreeSync(cwd)
            .then((syncResult) => {
              if (syncResult.synced) {
                log("[Context Handoff] Force-tier: worktree synced onto the latest default branch.", { level: "info" });
              } else {
                log(
                  `[Context Handoff] Force-tier: worktree sync ${syncResult.attempted ? "failed" : "was skipped"} ` +
                  `(${syncResult.reason}). The successor should sync onto the latest default branch itself.`,
                  { level: "warning" },
                );
              }
              return syncResult;
            })
            .catch(() => {});
        },
        beforeArmPickup: () =>
          core.waitForWorktreeSyncToSettle(cwd, {
            timeoutMs: FORCE_TIER_SYNC_ARM_TIMEOUT_MS,
            startGraceMs: FORCE_TIER_SYNC_START_GRACE_MS,
          }),
      });
    } catch (error) {
      log(
        `[Context Handoff] Force-tier auto-trigger threw: ${error.message}. ` +
        "The draft above was not stored; manual continuation is required.",
        { level: "error" },
      );
      return;
    }
    if (!result.ok) {
      log(
        `[Context Handoff] Force-tier auto-handoff failed: ${result.error || result.reason || "unknown failure"}. ` +
        "Manual continuation is required -- invoke the context-handoff skill.",
        { level: "error" },
      );
      if (result.seed && result.manualInstructions) {
        session.send({ prompt: result.manualInstructions, source: "system" }).catch((error) =>
          warnOnce("force-fallback-send-failed", `[Context Handoff] Force-tier manual-fallback send failed: ${error.message}`));
      }
      return;
    }
    if (result.stored?.id && result.seed) {
      state.pendingHandoff = {
        seed: result.seed,
        token: result.stored.id,
        storage: result.stored.storage,
        worktree: result.stored.metadata?.worktree || null,
      };
    }
    const pickup = result.pickup || { via: [] };
    if (pickup.pickedUp) {
      log(`[Context Handoff] Force-tier handoff picked up (${pickup.via.join(", ")}).`, { level: "info" });
    } else {
      if (pickup.spawnInFlight) {
        log(
          "[Context Handoff] Force-tier handoff stored and successor spawn acknowledged. " +
          `Manual seed if needed: ${result.seed}`,
          { level: "warning" },
        );
      } else {
        log(
          `[Context Handoff] Force-tier handoff stored (${result.stored?.storage}: ${result.stored?.id}), ` +
          `no automatic pickup confirmed. Relay this exact seed to resume:\n${result.seed}`,
          { level: "warning" },
        );
      }
      if (result.manualInstructions || result.seed) {
        const prompt = [
          result.manualInstructions || "",
          result.seed
            ? "Final short handoff prompt/seed -- relay it to the user VERBATIM:\n\n" +
              `\`\`\`text\n${result.seed}\n\`\`\``
            : "",
        ].filter(Boolean).join("\n\n");
        session.send({ prompt, source: "system" }).catch((error) =>
          warnOnce("force-fallback-send-failed", `[Context Handoff] Force-tier manual-fallback send failed: ${error.message}`));
      }
    }
  }

  function commitSampleState(sample, d, { tokenLimitChanged }) {
    committedSampleId = sample.id;
    latestCandidateSample = sample;
    latestAcceptedSample = sample;
    awaitingPostSwitchAccounting = null;
    state.currentTokens = d.currentTokens;
    state.tokenLimit = d.tokenLimit;
    state.conversationTokens = d.conversationTokens ?? 0;
    state.systemTokens = d.systemTokens ?? 0;
    state.toolDefinitionsTokens = d.toolDefinitionsTokens ?? 0;
    state.messagesLength = d.messagesLength;
    state.lastUtilization = d.tokenLimit > 0 ? d.currentTokens / d.tokenLimit : 0;
    if (tokenLimitChanged) {
      rearmTiersAboveUsage();
    }
    revalidatePendingNudge();
  }

  async function handleUsage(event, { retrySample = null } = {}) {
    if (isSubagentEvent(event)) return;
    const d = event.data;
    if (!d || typeof d !== "object") return;

    const eventModel = extractEventModel(d);
    const eventTier = extractEventContextTier(d);
    const hasModelRpc = typeof getSession()?.rpc?.model?.getCurrent === "function";

    if (!retrySample && awaitingPostSwitchAccounting) {
      const explicitMatchesActive = matchesPostSwitchFreshness(eventModel, eventTier);
      const limitChangedFromPreSwitch =
        awaitingPostSwitchAccounting.previousTokenLimits.size > 0 &&
        Number.isFinite(d.tokenLimit) &&
        d.tokenLimit > 0 &&
        !awaitingPostSwitchAccounting.previousTokenLimits.has(d.tokenLimit);
      if (!explicitMatchesActive && !limitChangedFromPreSwitch) {
        return;
      }
    }

    const explicitConflictsWithActive = Boolean(
      (eventModel && activeModel && eventModel !== activeModel) ||
      (eventTier && activeContextTier && eventTier !== activeContextTier),
    );
    if (explicitConflictsWithActive && !hasModelRpc) {
      return;
    }

    const initialModel = activeModel;
    const initialTier = activeContextTier;
    const sample = retrySample ?? {
      id: ++nextSampleId,
      event,
      model: eventModel ?? activeModel,
      contextTier: eventTier ?? activeContextTier,
      explicitModel: eventModel,
      explicitTier: eventTier,
    };

    if (!retrySample && !explicitConflictsWithActive) {
      latestCandidateSample = sample;
    }

    let revision = state.windowRevision;
    const fenceStillCurrent = (settings = null) => {
      if (revision !== state.windowRevision) return false;
      if (settings !== null && settings !== liveSettingsRevision) return false;
      if (latestCandidateSample && sample.id < latestCandidateSample.id) return false;
      if (retrySample) {
        return latestCandidateSample?.id === retrySample.id && retrySample.id >= committedSampleId;
      }
      return sample.id >= committedSampleId;
    };

    await refreshConfig();
    if (!fenceStillCurrent()) return;

    const settings = liveSettingsRevision;
    const liveModel = await readCurrentModelSnapshot();
    if (!fenceStillCurrent(settings)) return;

    // Reconcile sample provenance against live RPC model state before committing.
    if (sample.explicitModel || sample.explicitTier) {
      const modelConflicts = Boolean(sample.explicitModel && activeModel && sample.explicitModel !== activeModel);
      const tierConflicts = Boolean(sample.explicitTier && activeContextTier && sample.explicitTier !== activeContextTier);
      if (modelConflicts && liveModel?.modelId !== sample.explicitModel) {
        if (liveModelDiffersFrom(liveModel, activeModel, activeContextTier)) {
          invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
        }
        return;
      }
      if (tierConflicts && liveModel?.contextTier !== sample.explicitTier) {
        if (liveModelDiffersFrom(liveModel, activeModel, activeContextTier)) {
          invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
        }
        return;
      }
      if (liveModel) {
        const disagreesWithLive = Boolean(
          (sample.explicitModel && liveModel.modelId && sample.explicitModel !== liveModel.modelId) ||
          (sample.explicitTier && liveModel.contextTier && sample.explicitTier !== liveModel.contextTier),
        );
        if (disagreesWithLive) {
          invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
          return;
        }
      }
      const nextModel = sample.explicitModel ?? liveModel?.modelId ?? null;
      const nextTier = sample.explicitTier ?? liveModel?.contextTier ?? null;
      const preTransitionLimits = new Set(awaitingPostSwitchAccounting?.previousTokenLimits ?? []);
      if (state.tokenLimit > 0) preTransitionLimits.add(state.tokenLimit);
      const transitioned = applyModelTransition({
        nextModel,
        nextTier,
        explicitSwitch: false,
      });
      if (transitioned) {
        const freshnessMatched = matchesPostSwitchFreshness(sample.explicitModel, sample.explicitTier);
        const limitChanged =
          preTransitionLimits.size > 0 &&
          Number.isFinite(d.tokenLimit) &&
          d.tokenLimit > 0 &&
          !preTransitionLimits.has(d.tokenLimit);
        if (!freshnessMatched && !limitChanged) {
          return;
        }
        revision = state.windowRevision;
        sample.id = ++nextSampleId;
        latestCandidateSample = sample;
      }
      sample.model = activeModel;
      sample.contextTier = activeContextTier;
    } else if (retrySample) {
      if (liveModelDiffersFrom(liveModel, retrySample.model ?? activeModel, retrySample.contextTier ?? activeContextTier)) {
        invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
        return;
      }
      if (liveModel) {
        if (!activeModel && liveModel.modelId) activeModel = liveModel.modelId;
        if (!activeContextTier && liveModel.contextTier) activeContextTier = liveModel.contextTier;
        sample.model = activeModel;
        sample.contextTier = activeContextTier;
      }
    } else if (liveModelDiffersFrom(liveModel, initialModel, initialTier)) {
      const prevLimit = state.tokenLimit > 0 ? state.tokenLimit : null;
      const limitChanged = prevLimit !== null && Number.isFinite(d.tokenLimit) && d.tokenLimit > 0 && d.tokenLimit !== prevLimit;
      invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
      if (!limitChanged) {
        return;
      }
      revision = state.windowRevision;
      sample.id = ++nextSampleId;
      sample.model = activeModel;
      sample.contextTier = activeContextTier;
      latestCandidateSample = sample;
    } else if (liveModel) {
      if (!activeModel && liveModel.modelId) activeModel = liveModel.modelId;
      if (!activeContextTier && liveModel.contextTier) activeContextTier = liveModel.contextTier;
      sample.model = activeModel;
      sample.contextTier = activeContextTier;
    }

    const prevTokenLimit = state.tokenLimit;
    const tokenLimitChanged = prevTokenLimit > 0 && d.tokenLimit > 0 && d.tokenLimit !== prevTokenLimit;

    if (!automaticPressureHandlingEnabled(handoffConfig.mode)) {
      commitSampleState(sample, d, { tokenLimitChanged });
      dropPendingNudge();
      persistState();
      return;
    }
    if (currentOverride().paused) {
      commitSampleState(sample, d, { tokenLimitChanged });
      dropPendingNudge();
      persistState();
      return;
    }

    const observation = await observeNativeContext();
    if (!fenceStillCurrent(settings)) return;
    if (nativePressureDeferred(observation, handoffConfig.nativePressure)) {
      commitSampleState(sample, d, { tokenLimitChanged });
      deferNativePressure();
      persistState();
      return;
    }

    const usage = formatContextUsage(d.currentTokens, d.tokenLimit);
    const pressure = evaluatePressure(d.currentTokens, d.tokenLimit, { warn: true });

    if (
      automaticHandoffEnabled(handoffConfig.mode) &&
      pressure.force &&
      !observation.native &&
      !state.forceTriggered &&
      !state.handoffGenerated
    ) {
      const currentObservation = await observeNativeContext(true);
      if (!fenceStillCurrent(settings)) return;
      const forceLiveModel = await readCurrentModelSnapshot();
      if (!fenceStillCurrent(settings)) return;
      if (liveModelDiffersFrom(forceLiveModel, sample.model ?? activeModel, sample.contextTier ?? activeContextTier)) {
        invalidateUsageForModelSwitch(forceLiveModel.modelId, forceLiveModel.contextTier);
        return;
      }
      if (state.forceTriggered || state.handoffGenerated) return;
      if (!automaticHandoffEnabled(handoffConfig.mode) || currentOverride().paused) {
        commitSampleState(sample, d, { tokenLimitChanged });
        dropPendingNudge();
        persistState();
        return;
      }
      commitSampleState(sample, d, { tokenLimitChanged });
      if (currentObservation.native) {
        if (nativePressureDeferred(currentObservation, handoffConfig.nativePressure)) {
          deferNativePressure();
          persistState();
          return;
        }
        pendingNudge = "hard";
        state.hardReminderSent = true;
        state.softReminderSent = true;
        persistState();
        return;
      }
      state.forceTriggered = true;
      state.blockMutatingTools = true;
      state.handoffGenerated = true;
      state.hardReminderSent = true;
      state.softReminderSent = true;
      state.hardLogShown = true;
      state.softLogShown = true;
      log(
        `[Context Handoff] 🛑 Force threshold reached (${formatConfiguredThreshold(pressure, "force")}, ` +
        `${Math.round(pressure.forceThreshold).toLocaleString()} tokens; ` +
        `current ${usage.tokens}). Auto-generating and triggering a handoff now. ` +
        "Further mutating tool calls are denied for the remainder of this session.",
        { level: "error" },
      );
      autoForceHandoff(state.sessionId, state.cwd || process.cwd()).catch((error) =>
        log(`[Context Handoff] Force-tier handler threw: ${error.message}`, { level: "error" }));
      persistState();
      return;
    }

    commitSampleState(sample, d, { tokenLimitChanged });

    if (pressure.hard && !state.hardReminderSent && !state.handoffGenerated) {
      state.hardReminderSent = true;
      state.softReminderSent = true;
      pendingNudge = "hard";
    } else if (pressure.soft && !state.softReminderSent && !state.handoffGenerated) {
      state.softReminderSent = true;
      pendingNudge = "soft";
    }

    if (pressure.hard && !state.hardLogShown && !state.handoffGenerated) {
      state.hardLogShown = true;
      state.softLogShown = true;
      log(
        observation.native
          ? `[Context Handoff] Native checkpoint boundary reached (${usage.utilization}); ` +
            "custom force/cutover is suppressed. Preserve the native checkpoint before rollover."
          : `[Context Handoff] ⚠️ Context utilization ${usage.utilization} (${usage.tokens}; ` +
            `conversation ${(d.conversationTokens ?? 0).toLocaleString()}, ` +
            `system ${(d.systemTokens ?? 0).toLocaleString()}, ` +
            `tool-defs ${(d.toolDefinitionsTokens ?? 0).toLocaleString()}). ` +
            `Configured ${formatConfiguredThreshold(pressure, "hard")} hard threshold ` +
            `${Math.round(pressure.hardThreshold).toLocaleString()} tokens reached` +
            (automaticHandoffEnabled(handoffConfig.mode)
              ? "; auto-compaction still triggers at ~80%. Hand off NOW -- invoke the " +
                "context-handoff skill and trigger the handoff directly without asking first."
              : `. ${MANUAL_ONLY_PRESSURE_GUIDANCE}`),
        { level: "warning" },
      );
    } else if (pressure.soft && !state.softLogShown && !state.handoffGenerated) {
      state.softLogShown = true;
      log(
        observation.native
          ? `[Context Handoff] Native checkpoint preparation boundary reached (${usage.utilization}).`
          : `[Context Handoff] Context utilization ${usage.utilization} (${usage.tokens}; ` +
            `conversation ${(d.conversationTokens ?? 0).toLocaleString()}, ` +
            `system ${(d.systemTokens ?? 0).toLocaleString()}, ` +
            `tool-defs ${(d.toolDefinitionsTokens ?? 0).toLocaleString()}). ` +
            `Configured ${formatConfiguredThreshold(pressure, "soft")} threshold ` +
            `${Math.round(pressure.softThreshold).toLocaleString()} tokens reached. ` +
            (automaticHandoffEnabled(handoffConfig.mode)
              ? "Preserve the baton at the next clean boundary and, if work still remains, " +
                "trigger the handoff directly (invoke the context-handoff skill)."
              : MANUAL_ONLY_PRESSURE_GUIDANCE),
        { level: "warning" },
      );
    }

    persistState();
  }

  function attach(session) {
    nativeObserver = createNativeContextObserver({
      getMetadata: typeof session.rpc?.tools?.getCurrentMetadata === "function"
        ? () => session.rpc.tools.getCurrentMetadata()
        : undefined,
    });

    handoffConfigPromise.then((resolved) => {
      if (resolved.warning) {
        warnOnce(`initial-config:${resolved.warning}`, `[Context Handoff] ${resolved.warning}`);
      }
    });

    // Non-blocking initial model seed when the host exposes model.getCurrent().
    const initialRevision = state.windowRevision;
    void readCurrentModelSnapshot().then((snapshot) => {
      if (!snapshot || initialRevision !== state.windowRevision) return;
      if (!activeModel && snapshot.modelId) activeModel = snapshot.modelId;
      if (!activeContextTier && snapshot.contextTier) activeContextTier = snapshot.contextTier;
    });

    const reconcileLifecycleModel = (event) => {
      if (isSubagentEvent(event)) return;
      const d = event.data;
      if (!d || typeof d !== "object") return;
      applyModelTransition({
        nextModel: extractEventModel(d),
        nextTier: extractEventContextTier(d),
        explicitSwitch: false,
      });
    };
    session.on("session.start", reconcileLifecycleModel);
    session.on("session.resume", reconcileLifecycleModel);

    session.on("session.model_change", (event) => {
      if (isSubagentEvent(event)) return;
      const d = event.data;
      if (!d || typeof d !== "object") return;
      if (cleanString(d.source) === "agent") return;
      applyModelTransition({
        nextModel: extractEventModel(d),
        nextTier: extractEventContextTier(d),
        previousModel: extractPreviousModel(d),
        previousTier: extractPreviousContextTier(d),
        explicitSwitch: true,
      });
    });

    const clearPostSwitchGate = (event) => {
      if (isSubagentEvent(event)) return;
      awaitingPostSwitchAccounting = null;
    };
    session.on("user.message", clearPostSwitchGate);
    session.on("assistant.turn_start", clearPostSwitchGate);
    session.on("model.call_start", clearPostSwitchGate);

    session.on("session.idle", async (event) => {
      if (isSubagentEvent(event)) return;
      const settingsBeforeRefresh = liveSettingsRevision;
      await refreshConfig();
      if (settingsBeforeRefresh !== liveSettingsRevision && latestCandidateSample) {
        clearTimeout(usageRetryTimer);
        usageRetryTimer = null;
        const reloadRevision = state.windowRevision;
        const reloadSample = latestCandidateSample;
        await handleUsage(reloadSample.event, { retrySample: reloadSample });
        if (reloadRevision !== state.windowRevision) {
          return;
        }
        if (state.forceTriggered) {
          pendingNudge = null;
          return;
        }
      }
      if (!pendingNudge) return;
      if (
        latestCandidateSample &&
        (!latestAcceptedSample || latestCandidateSample.id > latestAcceptedSample.id)
      ) {
        return;
      }
      revalidatePendingNudge();
      if (!pendingNudge) return;
      if (currentOverride().paused) {
        dropPendingNudge();
        return;
      }
      const revision = state.windowRevision;
      const settings = liveSettingsRevision;
      const sampleAtStart = latestAcceptedSample;
      const candidateAtStart = latestCandidateSample;
      const observation = await observeNativeContext(true);
      await handoffConfigPromise;
      const liveModel = await readCurrentModelSnapshot();
      if (
        revision !== state.windowRevision ||
        settings !== liveSettingsRevision ||
        latestAcceptedSample?.id !== sampleAtStart?.id ||
        latestCandidateSample?.id !== candidateAtStart?.id ||
        (latestCandidateSample && (!latestAcceptedSample || latestCandidateSample.id > latestAcceptedSample.id))
      ) {
        return;
      }
      if (liveModelDiffersFrom(liveModel, sampleAtStart?.model ?? activeModel, sampleAtStart?.contextTier ?? activeContextTier)) {
        invalidateUsageForModelSwitch(liveModel.modelId, liveModel.contextTier);
        return;
      }
      if (nativePressureDeferred(observation, handoffConfig.nativePressure)) {
        deferNativePressure();
        return;
      }
      revalidatePendingNudge();
      if (!pendingNudge || state.handoffGenerated || currentOverride().paused) return;
      const level = pendingNudge;
      pendingNudge = null;
      if (level === "hard") {
        hardDelivered = true;
        softDelivered = true;
      } else {
        softDelivered = true;
      }
      const usage = formatContextUsage(state.currentTokens, state.tokenLimit);
      const msg = observation.native
        ? nativePressurePrompt(usage, level, observation)
        : `[Context Handoff] Context utilization is ${usage.utilization} (${usage.tokens}); ` +
          (!automaticHandoffEnabled(handoffConfig.mode)
            ? `${level} pressure threshold reached. ${MANUAL_ONLY_PRESSURE_GUIDANCE}`
            : level === "hard"
              ? "hard handoff threshold reached. Invoke the context-handoff skill NOW to " +
                "quiesce owned background work, sync the worktree, preserve the baton, and " +
                "trigger_handoff directly without asking first."
              : "soft handoff threshold reached. At your next clean boundary, invoke the " +
                "context-handoff skill to preserve the baton and, if work still remains, " +
                "trigger_handoff directly before the window gets tighter.");
      session.send({ prompt: msg, source: "system" }).catch((error) =>
        warnOnce("nudge-send-failed", `[Context Handoff] nudge send failed: ${error.message}`));
    });

    session.on("session.usage_info", async (event) => {
      if (isSubagentEvent(event)) return;
      await handleUsage(event);
    });

    session.on("assistant.usage", async (event) => {
      if (isSubagentEvent(event)) return;
      const d = event.data;
      const usage = fusionPhaseUsage(d);
      if (awaitingPostSwitchAccounting) {
        if (usage) return;
        const callModel = extractEventModel(d);
        const callTier = extractEventContextTier(d);
        if (matchesPostSwitchFreshness(callModel, callTier)) {
          awaitingPostSwitchAccounting = null;
        }
        return;
      }
      if (!usage) return;
      const revision = state.windowRevision;
      state.fusionPhaseUsage = usage;
      if (state.fusionNudgeSent) return;
      await refreshConfig();
      const fusionHandlingAllowed = () =>
        automaticPressureHandlingEnabled(handoffConfig.mode) && !currentOverride().paused;
      if (!fusionHandlingAllowed()) return;
      const settings = liveSettingsRevision;
      const observation = await observeNativeContext();
      if (revision !== state.windowRevision || !observation.native) return;
      if (settings !== liveSettingsRevision && !fusionHandlingAllowed()) return;
      if (state.fusionNudgeSent) return;
      const decision = fusionPressureDecision(usage, currentEffectiveThresholds(), {
        alreadyNudged: state.fusionNudgeSent,
      });
      if (!decision.nudge) return;
      state.fusionNudgeSent = true;
      const attempt = {};
      fusionNudgeAttempt = attempt;
      const rearm = () => {
        if (fusionNudgeAttempt !== attempt) return;
        fusionNudgeAttempt = null;
        state.fusionNudgeSent = false;
      };
      const prompt = fusionNewContextPrompt(usage);
      const phase = describeFusionPhaseUsage(usage);
      warnOnce(
        "fusion-phase-nudge",
        `[Context Handoff] Multi-model phase prompt window at ${phase.percent} (${phase.tokens}); ` +
        "asked the agent to checkpoint and call new_context.",
      );
      try {
        await session.send({ prompt, source: "system", mode: "immediate" });
        return;
      } catch (error) {
        if (fusionNudgeAttempt !== attempt) return;
        if (!fusionHandlingAllowed()) {
          rearm();
          return;
        }
        warnOnce(
          "fusion-immediate-failed",
          `[Context Handoff] Immediate multi-model nudge failed (${error.message}); queueing it instead.`,
        );
      }
      try {
        await session.send({ prompt, source: "system" });
        if (fusionNudgeAttempt === attempt) fusionNudgeAttempt = null;
      } catch (error) {
        warnOnce(
          "fusion-queued-failed",
          `[Context Handoff] Multi-model nudge send failed: ${error.message}`,
        );
        rearm();
      }
    });

    session.on("session.compaction_start", (event) => {
      if (isSubagentEvent(event)) return;
      log(
        `[Context Handoff] Compaction starting. ` +
        `Conversation tokens: ${event.data.conversationTokens?.toLocaleString() ?? "?"}, ` +
        `System tokens: ${event.data.systemTokens?.toLocaleString() ?? "?"}`,
        { level: "warning" },
      );
    });

    session.on("session.compaction_complete", (event) => {
      if (isSubagentEvent(event)) return;
      const d = event.data;
      if (!d.success) return;
      state.softReminderSent = false;
      state.hardReminderSent = false;
      state.softLogShown = false;
      state.hardLogShown = false;
      softDelivered = false;
      hardDelivered = false;
      state.blockMutatingTools = false;
      pendingNudge = null;
      state.windowRevision++;
      committedSampleId = ++nextSampleId;
      latestCandidateSample = null;
      latestAcceptedSample = null;
      awaitingPostSwitchAccounting = null;
      clearTimeout(usageRetryTimer);
      usageRetryTimer = null;
      clearWarnings();
      nativeDeferralNoticeShown = false;
      state.fusionPhaseUsage = null;
      state.fusionNudgeSent = false;
      fusionNudgeAttempt = null;
      nativeObserver.invalidate();
      log(
        `[Context Handoff] Compaction complete. ` +
        `${d.tokensRemoved?.toLocaleString() ?? "?"} tokens removed, ` +
        `${d.postCompactionTokens?.toLocaleString() ?? "?"} tokens remaining.`,
      );
    });

    session.on("session.context_cleared", (event) => {
      if (isSubagentEvent(event)) return;
      state.windowRevision++;
      committedSampleId = ++nextSampleId;
      latestCandidateSample = null;
      latestAcceptedSample = null;
      awaitingPostSwitchAccounting = null;
      clearTimeout(usageRetryTimer);
      usageRetryTimer = null;
      clearWarnings();
      nativeDeferralNoticeShown = false;
      state.softReminderSent = false;
      state.hardReminderSent = false;
      state.softLogShown = false;
      state.hardLogShown = false;
      softDelivered = false;
      hardDelivered = false;
      state.handoffGenerated = false;
      state.forceTriggered = false;
      state.blockMutatingTools = false;
      state.currentTokens = 0;
      state.conversationTokens = 0;
      state.systemTokens = 0;
      state.toolDefinitionsTokens = 0;
      state.messagesLength = 0;
      state.lastUtilization = 0;
      state.fusionPhaseUsage = null;
      state.fusionNudgeSent = false;
      fusionNudgeAttempt = null;
      pendingNudge = null;
      nativeObserver.invalidate();
      persistState();
    });

    session.on("session.tools_updated", (event) => {
      if (isSubagentEvent(event)) return;
      const transitioned = applyModelTransition({
        nextModel: extractEventModel(event.data),
        nextTier: extractEventContextTier(event.data),
        explicitSwitch: true,
      });
      if (transitioned) return;
      state.windowRevision++;
      clearWarnings();
      nativeObserver.invalidate();
      retryLatestUsage();
    });

    session.on("session.context_changed", (event) => {
      if (isSubagentEvent(event)) return;
      if (event.data?.cwd) state.cwd = event.data.cwd;
      state.windowRevision++;
      clearWarnings();
      nativeObserver.invalidate();
      retryLatestUsage();
    });
  }

  return {
    attach,
    bindConfig,
    awaitConfig: async () => {
      await handoffConfigPromise;
      return handoffConfig;
    },
    refreshConfig,
    getConfigStartDir: () => configStartDir,
    observeNativeContext,
    applyPressureOverride,
    onPermissionRequest,
  };
}
