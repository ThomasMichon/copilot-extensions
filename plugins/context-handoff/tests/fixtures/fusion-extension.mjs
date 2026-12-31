import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
await import(pathToFileURL(process.argv[2]).href);
const session = globalThis.nativeTestSession;
const commands = session.config.interaction?.commands ?? session.config.commands;
const command = commands.find((entry) => entry.name === "handoff-pressure");
const emit = async (type, data = {}, agentId) =>
  session.handlers.get(type)?.({ data, agentId });
const phase = (inputTokens) => ({
  model: "phase-model", inputTokens, maxPromptTokens: 1000,
  fusion: { fusionId: "f1", pattern: "critique", phaseKind: "draft" },
});
const newWindow = async () => {
  await emit("session.context_cleared", { messagesCleared: 8 });
  await emit("session.tools_updated", { model: "synthetic" });
};

const attempts = [];
let failSend = null;
session.send = async (message) => {
  attempts.push(message);
  if (failSend) await failSend(message);
  session.prompts.push(message.prompt);
};
const delivered = () => session.prompts.length;

await emit("session.tools_updated", { model: "synthetic" });

// Below the hard tier, and non-phase usage, never nudge.
await emit("assistant.usage", phase(300));
await emit("assistant.usage", { inputTokens: 990, maxPromptTokens: 1000 });
await emit("assistant.usage", phase(990), "child-agent");
assert.equal(attempts.length, 0);

// Hard-tier phase pressure nudges immediately, once per window.
await emit("assistant.usage", phase(950));
assert.equal(delivered(), 1);
assert.equal(attempts[0].mode, "immediate");
assert.match(session.prompts[0], /new_context/);
await emit("assistant.usage", phase(990));
assert.equal(attempts.length, 1);

// An immediate send that fails after the window advanced is not re-queued
// into the fresh window.
await newWindow();
failSend = async (message) => {
  if (message.mode === "immediate") {
    failSend = null;
    await emit("session.context_cleared", { messagesCleared: 8 });
    throw new Error("send rejected");
  }
};
await emit("assistant.usage", phase(950));
assert.equal(attempts.length, 2);
assert.equal(delivered(), 1);

// When both immediate and queued delivery fail, a later measurement retries.
await emit("session.tools_updated", { model: "synthetic" });
failSend = async () => { throw new Error("send rejected"); };
await emit("assistant.usage", phase(950));
assert.equal(attempts.length, 4);
assert.equal(attempts[3].mode, undefined);
assert.equal(delivered(), 1);
failSend = null;
await emit("assistant.usage", phase(960));
assert.equal(delivered(), 2);

// A tools/cwd revision bump during a failed delivery does not strand the latch.
await newWindow();
failSend = async () => {
  await emit("session.tools_updated", { model: "synthetic" });
  throw new Error("send rejected");
};
const beforeBump = attempts.length;
await emit("assistant.usage", phase(950));
assert.equal(attempts.length, beforeBump + 2);
failSend = null;
await emit("assistant.usage", phase(960));
assert.equal(delivered(), 3);

// A pause that lands while native observation is pending wins.
await newWindow();
const sessionDir = join(process.env.COPILOT_HOME, "session-state", "fusion-sid");
await mkdir(sessionDir, { recursive: true });
// Bind the session first so the pause inside observation stays within the
// observer's timeout.
await command.handler({ args: "status", sessionId: "fusion-sid" });
await emit("session.tools_updated", { model: "synthetic" });
let pausedDuringObservation = false;
const getMetadata = session.rpc.tools.getCurrentMetadata;
session.rpc.tools.getCurrentMetadata = async () => {
  if (!pausedDuringObservation) {
    pausedDuringObservation = true;
    await command.handler({ args: "pause", sessionId: "fusion-sid" });
  }
  return getMetadata();
};
const beforePause = attempts.length;
await emit("assistant.usage", phase(950));
assert.equal(pausedDuringObservation, true);
assert.equal(attempts.length, beforePause);
// A pause that lands while the immediate send is pending blocks the fallback,
// and resuming lets a later measurement nudge.
session.rpc.tools.getCurrentMetadata = getMetadata;
await command.handler({ args: "resume", sessionId: "fusion-sid" });
await newWindow();
failSend = async (message) => {
  failSend = null;
  assert.equal(message.mode, "immediate");
  await command.handler({ args: "pause", sessionId: "fusion-sid" });
  throw new Error("send rejected");
};
const beforeSendPause = attempts.length;
await emit("assistant.usage", phase(950));
assert.equal(attempts.length, beforeSendPause + 1);
await command.handler({ args: "resume", sessionId: "fusion-sid" });
await emit("assistant.usage", phase(960));
assert.equal(attempts.length, beforeSendPause + 2);
assert.equal(delivered(), 4);