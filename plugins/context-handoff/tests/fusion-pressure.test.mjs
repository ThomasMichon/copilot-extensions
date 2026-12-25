import { test } from "node:test";
import assert from "node:assert/strict";
import {
  describeFusionPhaseUsage, fusionNewContextPrompt, fusionPhaseUsage, fusionPressureDecision,
} from "../extensions/context-handoff/fusion-pressure.mjs";

const fusion = { fusionId: "f1", pattern: "critique", phaseKind: "draft", policy: "p", syntheticModel: "s" };

test("phase usage requires fusion attribution and a real prompt window", () => {
  assert.equal(fusionPhaseUsage({ inputTokens: 900, maxPromptTokens: 1000 }), null);
  assert.equal(fusionPhaseUsage({ inputTokens: 900, maxPromptTokens: 0, fusion }), null);
  assert.equal(fusionPhaseUsage({ maxPromptTokens: 1000, fusion }), null);
  assert.equal(fusionPhaseUsage({ inputTokens: 900, maxPromptTokens: 1000, fusion: {} }), null);
  const usage = fusionPhaseUsage({ inputTokens: 750, maxPromptTokens: 1000, model: "m-small", fusion });
  assert.equal(usage.utilization, 0.75);
  assert.equal(usage.model, "m-small");
  assert.equal(usage.phaseKind, "draft");
});

test("decision nudges at the hard tier of the phase window, once", () => {
  const thresholds = { softPercent: 50, hardPercent: 70, forcePercent: 79 };
  const low = fusionPhaseUsage({ inputTokens: 600, maxPromptTokens: 1000, fusion });
  const high = fusionPhaseUsage({ inputTokens: 700, maxPromptTokens: 1000, fusion });
  assert.equal(fusionPressureDecision(low, thresholds).nudge, false);
  assert.equal(fusionPressureDecision(high, thresholds).nudge, true);
  assert.equal(fusionPressureDecision(high, thresholds, { alreadyNudged: true }).nudge, false);
  assert.equal(fusionPressureDecision(null, thresholds).nudge, false);
});

test("token tiers use default percent tiers and invalid tiers fall back to defaults", () => {
  const tokenThresholds = { softTokens: 150_000, hardTokens: 180_000, forceTokens: 190_000 };
  const mid = fusionPhaseUsage({ inputTokens: 64_000, maxPromptTokens: 128_000, fusion });
  assert.equal(fusionPressureDecision(mid, tokenThresholds).nudge, false);
  const near = fusionPhaseUsage({ inputTokens: 125_000, maxPromptTokens: 128_000, fusion });
  assert.equal(fusionPressureDecision(near, tokenThresholds).nudge, true);
  assert.equal(fusionPressureDecision(near, { softPercent: 75, hardPercent: 60, forcePercent: 79 }).nudge, true);
});

test("prompt reports the phase window and directs checkpoint then new_context", () => {
  const usage = fusionPhaseUsage({ inputTokens: 700, maxPromptTokens: 1000, model: "m-small", fusion });
  assert.deepEqual(describeFusionPhaseUsage(usage), {
    percent: "70%", tokens: "700 / 1,000 tokens", via: "draft on m-small",
  });
  const prompt = fusionNewContextPrompt(usage);
  assert.match(prompt, /70% of its prompt window/);
  assert.match(prompt, /session_artifacts checkpoint/);
  assert.match(prompt, /call new_context\s+as the final tool call/);
  assert.match(prompt, /Do not trigger a new-owner handoff/);
});
