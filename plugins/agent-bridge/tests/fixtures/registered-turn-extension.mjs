// Run the real event callback and flusher against a caller-owned ASGI fixture.
import assert from "node:assert/strict";
import { setTimeout as delay } from "node:timers/promises";
import { activateBridgeExtension } from "../../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs";

const [base, sid] = process.argv.slice(2);
let onEvent;
await activateBridgeExtension({
  pluginRoot: process.cwd(),
  joinSession: async () => ({
    sessionId: sid,
    on: (listener) => { onEvent = listener; },
    log: async () => {},
  }),
});
assert.equal(typeof onEvent, "function");

async function observed(predicate) {
  const deadline = Date.now() + 5_000;
  let last;
  while (Date.now() < deadline) {
    const response = await fetch(`${base}/api/v1/live-sessions/${sid}`, {
      signal: AbortSignal.timeout(1_000),
    });
    if (response.ok) {
      last = await response.json();
      if (predicate(last)) return last.turn_observation;
    }
    await delay(25);
  }
  throw new Error(`expected registered observation, got ${JSON.stringify(last)}`);
}

await observed(() => true);
onEvent({ type: "assistant.turn_start", id: "missing", sessionId: sid, data: {} });
const missing = await observed((row) => row.turn_state === "running");
assert.equal(missing.turn_state, null);
assert.equal(missing.last_activity_at, null);

const start = new Date().toISOString();
onEvent({ type: "assistant.turn_start", id: "start", sessionId: sid, timestamp: start, data: {} });
const busy = await observed((row) => row.turn_observation?.turn_state === "busy");
assert.equal(busy.turn_state_source, "registration");
assert.equal(Date.parse(busy.last_activity_at), Date.parse(start));

const end = new Date().toISOString();
onEvent({ type: "assistant.turn_end", id: "end", sessionId: sid, timestamp: end, data: {} });
const idle = await observed((row) => row.turn_observation?.turn_state === "idle");
assert.equal(Date.parse(idle.last_activity_at), Date.parse(end));

onEvent({ type: "assistant.turn_start", id: "overlap-missing", sessionId: sid, data: {} });
const deadline = Date.now() + 5_000;
while (!(await (await fetch(`${base}/fixture/missing-pending`)).json()).pending) {
  assert.ok(Date.now() < deadline, "the missing-time POST must be held before ASGI ingress");
  await delay(25);
}
const successor = new Date().toISOString();
onEvent({ type: "assistant.turn_start", id: "overlap-real", sessionId: sid, timestamp: successor, data: {} });
await delay(25);
assert.ok((await fetch(`${base}/fixture/release-missing`, { method: "POST" })).ok);
const resumed = await observed((row) => row.turn_observation?.turn_state === "busy");
assert.equal(Date.parse(resumed.last_activity_at), Date.parse(successor));

onEvent({ type: "assistant.turn_end", id: "after-overlap", sessionId: sid, timestamp: new Date().toISOString(), data: {} });
await observed((row) => row.turn_observation?.turn_state === "idle");
onEvent({ type: "assistant.turn_start", id: "invalid", sessionId: sid, timestamp: "invalid", data: {} });
const invalid = await observed((row) => row.turn_state === "running");
assert.equal(invalid.turn_state, null);
assert.equal(invalid.last_activity_at, null);
