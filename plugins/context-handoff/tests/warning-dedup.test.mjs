import { test } from "node:test";
import assert from "node:assert/strict";

import { createWarningDeduplicator } from "../extensions/context-handoff/warning-dedup.mjs";
import { registerIntentObservation } from "../extensions/context-handoff/intent-observation.mjs";

test("createWarningDeduplicator emits each key once per window until cleared", () => {
  const logged = [];
  const dedup = createWarningDeduplicator((message, options) => logged.push({ message, options }));

  assert.equal(dedup.warnOnce("k1", "first warning"), true);
  assert.equal(dedup.warnOnce("k1", "first warning repeated"), false);
  assert.equal(dedup.warnOnce("k2", "second distinct warning"), true);
  assert.equal(logged.length, 2);

  dedup.clear("k1");
  assert.equal(dedup.warnOnce("k1", "first warning after reset"), true);
  assert.equal(dedup.warnOnce("k2", "still suppressed"), false);
  assert.equal(logged.length, 3);

  dedup.clear();
  assert.equal(dedup.warnOnce("k2", "emitted after full clear"), true);
  assert.equal(logged.length, 4);
});

test("createWarningDeduplicator never throws when the log sink fails", () => {
  const dedup = createWarningDeduplicator(() => {
    throw new Error("disconnected sink");
  });
  assert.equal(dedup.warnOnce("broken", "msg"), true);
  assert.equal(dedup.has("broken"), true);
});

test("intent-observation deduplicates unavailable-storage warnings across repeated retries", async () => {
  const handlers = new Map();
  const logs = [];
  const session = {
    sessionId: "sess-dedup",
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
      return () => {};
    },
    log(message, options) {
      logs.push({ message, options });
    },
    async send() {},
  };
  const emit = (event, data = {}, extra = {}) => {
    for (const fn of handlers.get(event) || []) fn({ type: event, data, ...extra });
  };

  let failStorage = true;
  const captured = [];
  const state = { sessionId: "sess-dedup", cwd: process.cwd() };
  const obs = registerIntentObservation(session, state, {
    allowAutomaticReplay: async () => false,
    createCorpus: () => ({
      capture(input) {
        if (failStorage) throw new Error("disk read-only");
        captured.push(input);
      },
      snapshot: () => null,
      page: () => null,
    }),
  });

  emit("user.message", { content: "Keep going", source: "user" }, { id: "ev-1" });
  emit("session.idle");
  emit("tool.execution_complete", { success: true });
  emit("session.idle");
  emit("tool.execution_complete", { success: true });

  assert.equal(logs.length, 1, "repeated retry failures must emit at most one warning");

  // Once storage recovers, pending input commits and the warning latch resets.
  failStorage = false;
  emit("session.idle");
  assert.equal(captured.length, 1);

  failStorage = true;
  emit("user.message", { content: "Next prompt", source: "user" }, { id: "ev-2" });
  assert.equal(logs.length, 2, "a new failure after recovery warns once again");
  emit("session.idle");
  assert.equal(logs.length, 2);

  await obs.dispose();
});

test("intent-observation tracks read and delivery warnings independently from capture retries", async () => {
  const handlers = new Map();
  const logs = [];
  let failSend = false;
  const session = {
    sessionId: "sess-indep",
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
      return () => {};
    },
    log(message, options) {
      logs.push({ message, options });
    },
    async send() {
      if (failSend) throw new Error("send rejected");
    },
  };

  let failSnapshot = true;
  const state = { sessionId: "sess-indep", cwd: process.cwd() };
  const obs = registerIntentObservation(session, state, {
    allowAutomaticReplay: async () => true,
    readGoal: async () => ({ status: "bound", goal: "Keep going", path: "effort.md" }),
    createCorpus: () => ({
      capture() {},
      snapshot() {
        if (failSnapshot) throw new Error("read failed");
        return { id: "snap-1", count: 1, home: "/tmp/intent" };
      },
      page: () => ({ records: [], next: null }),
    }),
  });

  // Repeated snapshot read failures must warn only once even though pending.size === 0.
  await obs.facts();
  await obs.facts();
  await obs.facts();
  assert.equal(logs.length, 1, "repeated read failures must not repeat the warning");

  // Recovery resets the read latch; a later read failure warns once again.
  failSnapshot = false;
  await obs.facts();
  failSnapshot = true;
  await obs.facts();
  await obs.facts();
  assert.equal(logs.length, 2, "read latch resets after recovery and deduplicates again");

  // Delivery failures are tracked independently and deduplicated across retries.
  failSnapshot = false;
  failSend = true;
  await obs.replay("startup-or-reconnect");
  await obs.replay("startup-or-reconnect");
  assert.equal(logs.length, 3, "repeated delivery failures must warn only once");

  failSend = false;
  await obs.replay("startup-or-reconnect");
  failSend = true;
  await obs.replay("compaction-complete");
  await obs.replay("compaction-complete");
  assert.equal(logs.length, 4, "delivery latch resets after successful send");

  await obs.dispose();
});
