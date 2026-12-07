// Multi-model (Fusion) phase pressure.
//
// session.usage_info reports currentTokens/tokenLimit against the session's
// selected model. When the host routes a turn through a multi-model pattern,
// each phase can run on a model with a smaller prompt window, and the host may
// defer automatic compaction and native rollover until the phase finishes. A
// long phase can then hit emergency truncation even though usage_info still
// looks comfortable. The root assistant.usage event carries the per-call
// inputTokens and maxPromptTokens for the model that actually served the call,
// plus fusion attribution, so it is the accurate signal for that window.

import { contextPressure, DEFAULT_THRESHOLDS } from "./thresholds.mjs";

function positiveInteger(value) {
  return Number.isFinite(value) && value > 0 ? value : null;
}

// Returns the true per-call prompt-window usage for a root multi-model phase
// call, or null when the event is not a usable multi-model phase measurement.
export function fusionPhaseUsage(data) {
  if (!data || typeof data !== "object") return null;
  const fusion = data.fusion;
  if (!fusion || typeof fusion !== "object" || !fusion.fusionId) return null;
  const maxPromptTokens = positiveInteger(data.maxPromptTokens);
  const inputTokens = Number.isFinite(data.inputTokens) && data.inputTokens >= 0
    ? data.inputTokens
    : null;
  if (maxPromptTokens == null || inputTokens == null) return null;
  return {
    inputTokens,
    maxPromptTokens,
    utilization: inputTokens / maxPromptTokens,
    model: typeof data.model === "string" && data.model ? data.model : null,
    pattern: typeof fusion.pattern === "string" ? fusion.pattern : null,
    phaseKind: typeof fusion.phaseKind === "string" ? fusion.phaseKind : null,
    role: typeof fusion.role === "string" ? fusion.role : null,
  };
}

// Evaluates a phase measurement against the effective thresholds; nudges at
// the hard tier, once per context window. Only percent tiers transfer to a
// phase window: absolute token tiers are sized for the selected model and could
// sit above a smaller phase window, so those use the default percent tiers.
export function fusionPressureDecision(usage, thresholds = DEFAULT_THRESHOLDS, { alreadyNudged = false } = {}) {
  if (!usage) return { nudge: false, pressure: null };
  const percentOnly = thresholds &&
    ["soft", "hard", "force"].every((tier) => thresholds[`${tier}Tokens`] == null);
  let pressure;
  try {
    pressure = contextPressure(
      usage.inputTokens, usage.maxPromptTokens, percentOnly ? thresholds : DEFAULT_THRESHOLDS,
    );
  } catch {
    pressure = contextPressure(usage.inputTokens, usage.maxPromptTokens);
  }
  return { nudge: pressure.hard && !alreadyNudged, pressure };
}

export function describeFusionPhaseUsage(usage) {
  const percent = `${Math.round(usage.utilization * 100)}%`;
  const tokens = `${usage.inputTokens.toLocaleString()} / ${usage.maxPromptTokens.toLocaleString()} tokens`;
  const via = [usage.phaseKind ?? usage.role, usage.model && `on ${usage.model}`]
    .filter(Boolean).join(" ");
  return { percent, tokens, via };
}

export function fusionNewContextPrompt(usage) {
  const { percent, tokens, via } = describeFusionPhaseUsage(usage);
  return `[Context Handoff -- native, multi-model phase] The current multi-model ` +
    `phase${via ? ` (${via})` : ""} is using ${percent} of its prompt window (${tokens}). ` +
    "The session-level context figure is measured against a different model and can " +
    "understate this. The host may defer automatic compaction and native rollover " +
    "while a multi-model phase is in flight, so this window can be truncated instead " +
    "of checkpointed. At your next safe tool boundary, do not start new long-running " +
    "work: write a compact session_artifacts checkpoint (objective and completion gate, " +
    "decisions, original approval evidence/limits and current holds, live obligations, " +
    "exactly one next action) under the host's revision contract, then call new_context " +
    "as the final tool call of this turn. Do not trigger a new-owner handoff merely for " +
    "token pressure.";
}
