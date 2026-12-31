import { test } from "node:test";
import assert from "node:assert/strict";

import {
  DELIVERY_SOURCE,
  InFlightMessages,
  MainTurn,
  PendingInputNotice,
  isSubAgentEvent,
  buildDeliveredSendOptions,
  consumedMessageId,
  deliveryPlan,
  escAttr,
  renderDeliveredPrompt,
  STATUS_CHECK_INLINE_GUIDANCE,
  PROMPT_REPLY_GUIDANCE,
  controlPlan,
  modeApplied,
  adoptSessionId,
  serializedRegister,
  REJECTED_RETRY_MS,
  drainInbox,
  drainControls,
} from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/delivery.mjs";

test("pending-input notice coalesces, preserves mute and ignores foreign root input", () => {
  let now = 0;
  const notice = new PendingInputNotice({ now: () => now, reminderMs: 100 });
  const input = { sessionId: "root" }, invocation = { sessionId: "root" };
  notice.offered("root", [{ id: 1 }]);
  assert.equal(notice.postTool(input, invocation, "root", false), undefined);
  const hint = notice.postTool(input, invocation, "root", true).additionalContext;
  assert.match(hint, /submitted when this session next goes idle/i);
  assert.match(hint, /do not end your turn solely for this notice/i);
  assert.doesNotMatch(hint, /END YOUR TURN/);
  notice.offered("root", [{ id: 2 }]);
  assert.equal(notice.postTool(input, invocation, "root", true), undefined);
  now = 100;
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /2 pending/);
  const event = { type: "user.message", data: {
    source: "agent-bridge", content: '<agent-message msg-id="1">body</agent-message>',
  } };
  notice.observe({ ...event, sessionId: "other" }, "root");
  notice.observe({ ...event, agentId: "child" }, "root");
  now = 200;
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /2 pending/);
  notice.observe(event, "root");
  now = 300;
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /1 pending/);
  notice.observe({ ...event, data: {
    ...event.data, content: '<agent-message msg-id="2">body</agent-message>',
  } }, "root");
  notice.offered("root", [{ id: 3 }]);
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /1 pending/);
  notice.offered("successor", []);
  assert.equal(notice.postTool(input, invocation, "root", true), undefined);
});

test("bounded pending-input overflow stays incomplete rather than inventing an empty inbox", () => {
  const notice = new PendingInputNotice({ limit: 1 });
  notice.offered("root", [{ id: 1 }, { id: 2 }]);
  assert.equal(notice.pending.size, 1);
  notice.observe({ type: "user.message", data: {
    source: "agent-bridge", content: '<agent-message msg-id="1">body</agent-message>',
  } }, "root");
  assert.match(notice.postTool(
    { sessionId: "root" }, { sessionId: "root" }, "root", true,
  ).additionalContext, /incomplete/);
});

test("pending notification cannot resurrect input consumed while the inbox read was awaiting", async () => {
  const inFlight = new InFlightMessages();
  const observed = [], sent = [], acks = [];
  await drainInbox("root", {
    inFlight,
    getJson: async () => {
      inFlight.observe({ type: "user.message", data: {
        source: "agent-bridge", content: '<agent-message msg-id="1">body</agent-message>',
      } });
      return { messages: [{ id: 1, body: "body" }] };
    },
    session: { send: async (options) => sent.push(options) },
    post: async (_method, _route, body) => acks.push(body.ids),
    onPending: (_sid, messages) => observed.push(messages),
  });
  assert.deepEqual(observed, [[]]);
  assert.deepEqual(sent, []);
  assert.deepEqual(acks, [[1]]);
});

for (const newline of ["\n", "\n\n", "\r\n", "\r\n\r\n"]) {
  test(`legacy ACK requires a leading envelope after ${JSON.stringify(newline)}`, async () => {
    const message = { id: 1, body: "original" };
    const inFlight = new InFlightMessages();
    const acks = [], sends = [];
    const deps = {
      inFlight, getJson: async () => ({ messages: [message] }),
      session: { send: async (options) => { sends.push(options); return "accepted"; } },
      post: async (_method, _path, body) => { acks.push(body.ids); return true; },
    };
    await drainInbox("root", deps);
    const delivery = buildDeliveredSendOptions({ id: 2, body: renderDeliveredPrompt(message) });
    const observe = (content, transformedContent) => inFlight.observe({
      type: "user.message", data: { source: DELIVERY_SOURCE, content, transformedContent },
    });
    const runtimePrefix = "<current_datetime>2026-01-02T00:00:00Z</current_datetime>" + newline;
    observe(delivery.displayPrompt);
    observe(runtimePrefix + delivery.displayPrompt);
    observe(delivery.displayPrompt, delivery.prompt);
    await drainInbox("root", deps);
    assert.deepEqual(acks, []);
    assert.equal(sends.length, 1);
    observe(runtimePrefix + renderDeliveredPrompt(message));
    await drainInbox("root", deps);
    assert.deepEqual(acks, [[1]]);
    assert.equal(sends.length, 1);
  });
}

test("successful submission clears only its own notice while a failed send stays pending", async () => {
  const notice = new PendingInputNotice();
  const inFlight = new InFlightMessages();
  const acks = [];
  await drainInbox("root", {
    inFlight,
    getJson: async () => ({ messages: [{ id: 1 }, { id: 2 }] }),
    session: { send: async (options) => {
      if (options.prompt.includes('msg-id="2"')) throw new Error("SDK refused");
      return "sdk-one";
    } },
    post: async (_method, _route, body) => acks.push(body.ids),
    onPending: (sid, messages) => notice.offered(sid, messages),
    onSubmitted: (sid, id) => notice.confirmed(sid, id),
  });
  assert.deepEqual([...notice.pending], [2]);
  assert.deepEqual(acks, []);
  assert.deepEqual([...inFlight.pending.keys()], [1, 2]);
  assert.equal(inFlight.consumed.size, 0);
});

test("PendingInputNotice.held clears notice reversibly without confirming or clearing overflow", () => {
  let now = 0;
  const notice = new PendingInputNotice({ now: () => now, reminderMs: 100 });
  const input = { sessionId: "root" }, invocation = { sessionId: "root" };
  notice.offered("root", [{ id: 1 }]);
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /1 pending/);
  notice.held("other", 1);
  assert.deepEqual([...notice.pending], [1]);
  notice.held("root", 1);
  assert.equal(notice.pending.size, 0);
  assert.equal(notice.postTool(input, invocation, "root", true), undefined);
  // Reversible: once the hold clears, offering the same id can surface again.
  notice.offered("root", [{ id: 1 }]);
  assert.match(notice.postTool(input, invocation, "root", true).additionalContext, /1 pending/);

  const bounded = new PendingInputNotice({ limit: 1 });
  bounded.offered("root", [{ id: 1 }, { id: 2 }]);
  bounded.held("root", 1);
  assert.equal(bounded.pending.size, 0);
  assert.match(bounded.postTool(input, invocation, "root", true).additionalContext, /incomplete/);
});

test("drainInbox clears pending notice for held exact-session, post-abort snapshot throw, and held interrupt", async () => {
  const input = { sessionId: "root" }, invocation = { sessionId: "root" };

  // 1. Exact-session mismatch held on initial check.
  {
    const notice = new PendingInputNotice();
    const inFlight = new InFlightMessages();
    await drainInbox("root", {
      inFlight,
      getJson: async () => ({
        messages: [{ id: 7, body: "hi", exact_session: true, original_session_id: "other" }],
      }),
      session: { send: async () => assert.fail("held exact message must not send") },
      post: async () => true,
      onPending: (sid, msgs) => notice.offered(sid, msgs),
      onSubmitted: (sid, id) => notice.confirmed(sid, id),
      onHeld: (sid, id) => notice.held(sid, id),
    });
    assert.equal(notice.pending.size, 0);
    assert.equal(notice.postTool(input, invocation, "root", true), undefined);
  }

  // 2. First exact-session snapshot passes, second snapshot before send throws.
  {
    const notice = new PendingInputNotice();
    const inFlight = new InFlightMessages();
    let snapshots = 0;
    await drainInbox("root", {
      inFlight,
      getJson: async () => ({
        messages: [
          { id: 10, body: "first", exact_session: true, original_session_id: "root" },
          { id: 11, body: "second" },
        ],
      }),
      session: {
        rpc: { metadata: { snapshot: async () => {
          snapshots++;
          if (snapshots === 1) return { sessionId: "root" };
          throw new Error("snapshot unavailable before send");
        } } },
        send: async () => assert.fail("message must not send after second snapshot error"),
      },
      post: async () => true,
      onPending: (sid, msgs) => notice.offered(sid, msgs),
      onSubmitted: (sid, id) => notice.confirmed(sid, id),
      onHeld: (sid, id) => notice.held(sid, id),
    });
    assert.equal(snapshots, 2);
    assert.equal(notice.pending.size, 0);
    assert.equal(notice.postTool(input, invocation, "root", true), undefined);
  }

  // 3. Interrupt held behind an uncertain earlier send clears interrupt and trailing batch items,
  // while preserving the earlier uncertain send's pending notice.
  {
    const notice = new PendingInputNotice();
    const inFlight = new InFlightMessages();
    inFlight.sent({ id: 1, body: "uncertain" });
    inFlight.uncertain.add(1);
    notice.offered("root", [{ id: 1 }]);
    await drainInbox("root", {
      inFlight,
      getJson: async () => ({
        messages: [
          { id: 2, body: "stop", delivery: "interrupt" },
          { id: 3, body: "after" },
        ],
      }),
      session: {
        abort: async () => assert.fail("held interrupt must not abort"),
        send: async () => assert.fail("held interrupt must not send"),
      },
      post: async () => true,
      onPending: (sid, msgs) => notice.offered(sid, msgs),
      onSubmitted: (sid, id) => notice.confirmed(sid, id),
      onHeld: (sid, id) => notice.held(sid, id),
    });
    assert.deepEqual([...notice.pending], [1]);
  }
});

for (const failure of [false, true]) {
  test(`legacy ${failure ? "uncertain" : "accepted"} SDK input is not ACKed or resubmitted before consumption`, async () => {
    const message = { id: 1, body: "original" };
    const inFlight = new InFlightMessages();
    const sends = [], acknowledgements = [];
    const deps = {
      inFlight, getJson: async () => ({ messages: [message] }),
      session: { send: async (options) => {
        sends.push(options);
        if (failure) throw new Error("SDK reply lost after possible effect");
        return "accepted";
      } },
      post: async (_method, _path, body) => { acknowledgements.push(body.ids); return true; },
    };
    await drainInbox("root", deps);
    await drainInbox("root", deps);
    assert.equal(sends.length, 1);
    assert.deepEqual(acknowledgements, []);
    inFlight.observe(recorded(message));
    for (let id = 100; id <= 150; id++) inFlight.observe(recorded({ id }));
    await drainInbox("root", deps);
    assert.equal(sends.length, 1);
    assert.deepEqual(acknowledgements, [[1]]);
    assert.equal(inFlight.unacknowledgedConsumed.size, 0);
  });
}

for (const response of [{ messages: [] }, null]) {
  test(`consumed legacy IDs settle after ${response ? "empty" : "failed"} pending polls`, async () => {
    const message = { id: 1, body: "original" };
    const inFlight = new InFlightMessages(1);
    const sends = [], acknowledgements = [];
    let acknowledge = false;
    const deps = {
      inFlight, getJson: async () => ({ messages: [message] }),
      session: { send: async (options) => { sends.push(options); return "accepted"; } },
      post: async (_method, _path, body) => {
        acknowledgements.push(body.ids);
        return acknowledge;
      },
    };
    await drainInbox("root", deps);
    inFlight.observe(recorded(message));
    deps.getJson = async () => response;
    await drainInbox("root", deps);
    assert.deepEqual(acknowledgements, [[1]]);
    assert.deepEqual([...inFlight.unacknowledgedConsumed], [1]);
    acknowledge = true;
    await drainInbox("root", deps);
    assert.deepEqual(acknowledgements, [[1], [1]]);
    assert.equal(inFlight.unacknowledgedConsumed.size, 0);
    assert.doesNotThrow(() => inFlight.sent({ id: 2 }));
    assert.equal(sends.length, 1);
  });
}

test("legacy pending capacity retains original fences instead of evicting and resending", async () => {
  const { deps, calls } = interruptHarness([{ id: 1 }, { id: 2 }], { consume: false });
  deps.inFlight = new InFlightMessages(1);
  await drainInbox("root", deps);
  await drainInbox("root", deps);
  assert.equal(calls.filter(([kind]) => kind === "send").length, 1);
  assert.deepEqual([...deps.inFlight.pending.keys()], [1]);
  assert.equal(calls.some(([kind]) => kind === "ack"), false);
});

test("a same-process resume switches registration to the resumed id", () => {
  const state = { sessionId: null, registered: false };
  assert.equal(adoptSessionId(state, "placeholder"), true); // late id: register it
  state.registered = true;
  assert.equal(adoptSessionId(state, "placeholder"), false); // same id: nothing to do
  assert.equal(adoptSessionId(state, undefined), false); // an event without an id
  assert.equal(adoptSessionId(state, "resumed"), true); // the resume renamed it
  assert.deepEqual(state, { sessionId: "resumed", nativeSessionId: "resumed", registered: false });
  assert.equal(adoptSessionId(state, "resumed"), false);
});

function deferredPoster() {
  const calls = [];
  const post = (id) => new Promise((resolve) => calls.push({ id, resolve }));
  return { calls, post };
}
const tick = () => new Promise((r) => setTimeout(r, 0));

test("a resumed id refused for a crashed predecessor's row keeps the placeholder serving", async () => {
  // The resumed conversation's id still has the crashed process's expired row:
  // the bridge refuses this process for it (incarnation mismatch).
  let clock = 1_000;
  const state = { sessionId: "placeholder", registered: false };
  const posts = [];
  const post = async (id) => { posts.push(id); return id === "resumed" ? "rejected" : true; };
  const register = serializedRegister(state, post, () => {}, { now: () => clock });
  await register();
  assert.equal(adoptSessionId(state, "resumed", clock), true);
  await register();
  assert.deepEqual(posts, ["placeholder", "resumed", "placeholder"]);
  assert.deepEqual([state.sessionId, state.registered], ["placeholder", true]);  // inbox/flush go on
  assert.equal(adoptSessionId(state, "resumed", clock + 1), false);  // not re-tried on every event
  await register();  // a heartbeat refreshes the placeholder
  assert.equal(posts.at(-1), "placeholder");
  clock += REJECTED_RETRY_MS;
  assert.equal(adoptSessionId(state, "resumed", clock), true);  // retried later (the row may be purged)
  assert.deepEqual(await register.close(), ["placeholder"]);
});

test("an accepted id-only registration later refused for the same id revokes delivery and cleanup", async () => {
  // The first registration went out before this process's identity was known
  // and was accepted onto another incarnation's row; the next heartbeat, with
  // pid and start time, is refused for that very id.
  const state = { sessionId: "resumed", registered: false };
  let refuse = false;
  const posts = [];
  const post = async (id) => { posts.push(id); return refuse ? "rejected" : true; };
  const register = serializedRegister(state, post);
  assert.equal(await register(), true);
  assert.equal(state.registered, true);
  refuse = true;
  assert.equal(await register(), false);
  assert.deepEqual([state.sessionId, state.registered], ["resumed", false]);  // inbox/flush stop
  assert.deepEqual(await register.close(), []);  // shutdown leaves the other process's row alone
  assert.deepEqual(posts, ["resumed", "resumed"]);
});

test("a revoked id is served again once the other incarnation's row is gone", async () => {
  const state = { sessionId: "resumed", registered: false };
  let result = true;
  const register = serializedRegister(state, async () => result);
  await register();
  result = "rejected";
  await register();
  assert.equal(state.registered, false);
  result = true;  // the other row was purged: the next heartbeat registers it
  assert.equal(await register(), true);
  assert.equal(state.registered, true);
  assert.deepEqual(await register.close(), ["resumed"]);
});

test("an old id refused after a rename is no longer deregistered at shutdown", async () => {
  // The placeholder was registered; its in-flight heartbeat comes back refused
  // (its row now belongs to another process) only after a resume renamed it.
  const state = { sessionId: "placeholder", registered: false };
  const { calls, post } = deferredPoster();
  const register = serializedRegister(state, post);
  const first = register();
  await tick();
  calls[0].resolve(true);
  await first;
  const beat = register();
  await tick();
  adoptSessionId(state, "resumed");
  calls[1].resolve("rejected");  // the placeholder's heartbeat
  await tick();
  calls[2].resolve(true);  // the resumed id registers
  await beat;
  assert.deepEqual([state.sessionId, state.registered], ["resumed", true]);
  assert.deepEqual(await register.close(), ["resumed"]);  // not the other process's placeholder row
});

test("registration waits for ready (the session metadata) and shutdown stops the wait", async () => {
  const state = { sessionId: "placeholder", registered: false };
  let release;
  const ready = new Promise((resolve) => { release = resolve; });
  const posts = [];
  const register = serializedRegister(state, async (id) => { posts.push(id); return true; },
    () => {}, { ready });
  const first = register();
  await tick();
  assert.deepEqual(posts, []);  // nothing registers before the metadata settles
  adoptSessionId(state, "resumed");  // a resume meanwhile: only the current id posts
  release();
  assert.equal(await first, true);
  assert.deepEqual(posts, ["resumed"]);

  const waiting = { sessionId: "s", registered: false };
  const never = serializedRegister(waiting, async () => true, () => {}, { ready: new Promise(() => {}) });
  never();
  assert.deepEqual(await never.close(), []);  // close() doesn't hang on a slow lookup
  assert.equal(waiting.registered, false);
});

test("prepared rollover defers its successor when predecessor refresh or naming is unavailable", async () => {
  const state = { sessionId: "old", registered: false };
  let mode = "ready";
  const posts = [];
  const register = serializedRegister(state, async (id, metadata) => {
    posts.push({ id, metadata });
    return mode !== "offline";
  }, () => {}, { prepare: async () => mode === "unknown"
    ? { clear_targeting_metadata: true } : { machine: "current" } });
  await register();
  adoptSessionId(state, "new");
  mode = "offline";
  assert.equal(await register(), false);
  mode = "unknown";
  assert.equal(await register(), false);
  assert.deepEqual(posts.map((entry) => entry.id), ["old", "old", "old"]);
  mode = "ready";
  assert.equal(await register(), true);
  assert.deepEqual(posts.map((entry) => entry.id), ["old", "old", "old", "old", "new"]);
  assert.equal(posts.at(-2).metadata, posts.at(-1).metadata);
  await register.close();
});

test("a predecessor incarnation rejection never rejects the new id or deregisters the foreign row", async () => {
  const state = { sessionId: "old", registered: false };
  let replaced = false;
  const register = serializedRegister(state, async (id) =>
    id === "old" && replaced ? "rejected" : true,
  () => {}, { prepare: async () => ({ machine: "current" }) });
  await register();
  replaced = true;
  adoptSessionId(state, "new");
  assert.equal(await register(), true);
  assert.equal(state.sessionId, "new");
  assert.equal(state.rejectedIds.has("old"), true);
  assert.equal(state.rejectedIds.has("new"), false);
  assert.deepEqual(await register.close(), ["new"]);
});

test("shutdown stops an uncompleted metadata preparation without posting", async () => {
  const state = { sessionId: "s", registered: false };
  let posted = false;
  const register = serializedRegister(state, async () => { posted = true; return true; },
    () => {}, { prepare: () => new Promise(() => {}) });
  register();
  await tick();
  assert.deepEqual(await register.close(), []);
  assert.equal(posted, false);
});

test("shutdown drains a pending registration and returns every id to deregister", async () => {
  const state = { sessionId: "placeholder", registered: false };
  const { calls, post } = deferredPoster();
  const register = serializedRegister(state, post);
  register();
  await tick();
  adoptSessionId(state, "resumed");  // a resume while the placeholder's POST is pending
  const closing = register.close();
  register();  // a heartbeat after shutdown began: not admitted
  let done = false;
  closing.then(() => { done = true; });
  await tick();
  assert.equal(done, false);  // waits for the in-flight registration
  calls[0].resolve(true);
  const ids = await closing;
  await tick();
  assert.deepEqual(calls.map((c) => c.id), ["placeholder"]);  // the resumed id is never posted after it
  assert.deepEqual(ids, ["placeholder"]);
});

test("a rename while the old id's registration is in flight registers the new id before ready", async () => {
  const state = { sessionId: "placeholder", registered: false };
  const { calls, post } = deferredPoster();
  const register = serializedRegister(state, post);
  const first = register();
  await tick();
  adoptSessionId(state, "resumed");
  const second = register();  // the rename's own registration
  calls[0].resolve(true);     // the old id's request completes first
  await tick();
  assert.equal(state.registered, false);  // not ready: the current id isn't registered yet
  assert.deepEqual(calls.map((c) => c.id), ["placeholder", "resumed"]);
  calls[1].resolve(true);
  await first;
  await tick();
  assert.equal(state.registered, true);
  calls.slice(2).forEach((c) => c.resolve(true));
  await second;
  assert.ok(calls.slice(1).every((c) => c.id === "resumed"));
});

test("a heartbeat queued before a rename never registers the old id after the new one", async () => {
  const state = { sessionId: "placeholder", registered: true };
  const { calls, post } = deferredPoster();
  const register = serializedRegister(state, post);
  const inFlight = register();
  const heartbeat = register();  // queued behind it, before the rename
  await tick();
  adoptSessionId(state, "resumed");
  const renamed = register();
  for (let i = 0; i < 6 && calls.some((c) => !c.done); i++) {
    for (const c of calls) if (!c.done) { c.done = true; c.resolve(true); }
    await tick();
  }
  await Promise.all([inFlight, heartbeat, renamed]);
  const ids = calls.map((c) => c.id);
  assert.equal(ids[0], "placeholder");
  assert.ok(ids.slice(1).every((id) => id === "resumed"), ids.join(","));
  assert.equal(state.registered, true);
  // Shutdown deregisters both rows this process registered, newest first.
  assert.deepEqual(await register.close(), ["resumed", "placeholder"]);
});

test("buildDeliveredSendOptions always tags an explicit non-user source", () => {
  const options = buildDeliveredSendOptions({
    id: 1,
    sender: "peer-agent",
    body: "hello",
  });
  assert.equal(options.source, "agent-bridge");
  assert.equal(options.source, DELIVERY_SOURCE);
  // Must satisfy the runtime's `agent-<agent-id>` provenance-tag shape
  // (SendRequest.source) so apply_public_send_admission never defaults this
  // delivery to source: "user" and collides with a real operator keystroke.
  assert.match(options.source, /^agent-.+/);
});

test("buildDeliveredSendOptions carries source even with minimal message fields", () => {
  // No sender, no kind, no reply_to -- the degenerate case must still tag source.
  const options = buildDeliveredSendOptions({ id: 2, body: "" });
  assert.equal(options.source, "agent-bridge");
  assert.equal(typeof options.prompt, "string");
  assert.equal(typeof options.displayPrompt, "string");
});

test("native visible prompt includes attributed peer text without changing the agent envelope", () => {
  const msg = { id: 20, sender: "peer\nother", reply_to: "route", body: "First\r\nsecond\tline\u001b" };
  const options = buildDeliveredSendOptions(msg);
  assert.equal(options.displayPrompt, "Message from peer (via agent-bridge)\n\nFirst\nsecond\tline");
  assert.equal(options.prompt, renderDeliveredPrompt(msg));
  assert.equal(options.source, DELIVERY_SOURCE);
});

test("visible peer text has a bounded preview without splitting a surrogate pair", () => {
  const msg = { id: 21, body: "a".repeat(3999) + "🙂private-tail" };
  const options = buildDeliveredSendOptions(msg);
  assert.equal(options.displayPrompt,
    "Message from peer (via agent-bridge)\n\n" + "a".repeat(3999) + "\n[Message preview truncated]");
  assert.equal(options.prompt, renderDeliveredPrompt(msg));
});

test("buildDeliveredSendOptions never omits source regardless of message shape", () => {
  const shapes = [
    { id: 3, sender: "a", body: "x" },
    { id: 4, sender: "a", body: "x", kind: "notify" },
    { id: 5, sender: "a", body: "x", kind: "status-check" },
    { id: 6, sender: "a", body: "x", reply_to: 2 },
    { id: 7, sender: null, body: "x" },
  ];
  for (const msg of shapes) {
    const options = buildDeliveredSendOptions(msg);
    assert.ok(
      Object.prototype.hasOwnProperty.call(options, "source"),
      `source missing for message shape: ${JSON.stringify(msg)}`,
    );
    assert.equal(options.source, "agent-bridge");
  }
});

test("deliveryPlan preserves explicit queue and refuses unknown delivery", () => {
  const queued = deliveryPlan({ id: 8, sender: "a", body: "x", delivery: "queue" });
  assert.equal(queued.abortFirst, false);
  assert.equal(queued.options.mode, undefined);
  assert.equal(queued.options.source, DELIVERY_SOURCE);

  assert.throws(() => deliveryPlan({ id: 9, delivery: "later" }), /unknown message delivery/);
});

test("deliveryPlan maps steer to immediate send without abort", () => {
  const plan = deliveryPlan({ id: 10, sender: "a", body: "x", delivery: "steer" });
  assert.equal(plan.abortFirst, false);
  assert.equal(plan.options.mode, "immediate");
  assert.equal(plan.options.source, DELIVERY_SOURCE);
});

test("a legacy peer message defaults to immediate steering, never implicit SDK enqueue", () => {
  const plan = deliveryPlan({ id: 14, sender: "peer", body: "continue" });
  assert.equal(plan.options.mode, "immediate");
  assert.equal(plan.abortFirst, false);
  assert.equal(plan.options.source, DELIVERY_SOURCE);
});

test("ordinary peer kinds interject into a busy main turn without aborting it", async () => {
  const messages = ["prompt", "notify", "status-check"].map((kind, index) => ({
    id: index + 20, sender: "peer", body: "update", kind,
  }));
  const { calls, deps } = interruptHarness(messages);
  const mainTurn = new MainTurn();
  mainTurn.observe({ type: "assistant.turn_start", data: {} });
  assert.deepEqual(await drainInbox("s", { ...deps, mainTurn }), [20, 21, 22]);
  assert.deepEqual(calls, [
    ["send", "immediate"], ["send", "immediate"], ["send", "immediate"],
    ["ack", [20, 21, 22]],
  ]);
});

test("an immediate message consumed before send resolves is not replayed by a later interrupt", async () => {
  const message = { id: 30, sender: "peer", body: "update", delivery: "steer" };
  const inFlight = new InFlightMessages();
  const { deps } = interruptHarness([message]);
  deps.session.send = async () => { inFlight.observe(recorded(message)); };
  assert.deepEqual(await drainInbox("s", { ...deps, inFlight }), [30]);
  assert.deepEqual(inFlight.takeBefore(31), []);
});

test("consumption memory is bounded and nested events cannot consume root messages", () => {
  const inFlight = new InFlightMessages(2);
  for (const id of [1, 2, 3]) inFlight.observe(recorded({ id }));
  assert.equal(inFlight.consumed.size, 2);
  const message = { id: 4 };
  inFlight.sent(message);
  inFlight.observe({ ...recorded(message), agentId: "child" });
  assert.deepEqual(inFlight.takeBefore(5), [message]);
});

test("deliveryPlan maps interrupt to abort, then an immediate send", () => {
  const plan = deliveryPlan({ id: 11, sender: "a", body: "x", delivery: "interrupt" });
  assert.equal(plan.abortFirst, true);
  // Immediate, so the interrupting message is not queued behind earlier
  // enqueued messages the abort releases.
  assert.equal(plan.options.mode, "immediate");
  assert.equal(plan.options.source, DELIVERY_SOURCE);
});

test("idle peer steering enqueues a new turn rather than interjecting into no active turn", () => {
  const msg = { id: 12, sender: "peer", body: "pending work", delivery: "steer" };
  assert.equal(deliveryPlan(msg, { mainTurnRunning: false }).options.mode, "enqueue");
  assert.equal(deliveryPlan(msg, { mainTurnRunning: true }).options.mode, "immediate");
});

test("deliveryPlan sends an interrupt immediately, without abort, when no main turn runs", () => {
  const plan = deliveryPlan(
    { id: 12, sender: "a", body: "x", delivery: "interrupt" }, { mainTurnRunning: false },
  );
  assert.equal(plan.abortFirst, false);
  assert.equal(plan.options.mode, "immediate");
  assert.equal(
    deliveryPlan({ id: 13, delivery: "interrupt" }, { mainTurnRunning: true }).abortFirst, true,
  );
});

// Sub-agent events in the CLI's real shape: ``agentId`` on the event envelope.
const sub = (type, data = {}) => ({ type, agentId: "df92a1", id: `s-${type}`, data });

test("isSubAgentEvent reads the envelope agentId and the legacy data markers", () => {
  assert.equal(isSubAgentEvent(sub("assistant.turn_start", { parentToolCallId: "tc" })), true);
  assert.equal(isSubAgentEvent({ type: "tool.execution_start", data: { parentToolCallId: "tc" } }), true);
  assert.equal(isSubAgentEvent({ type: "assistant.message", data: { agentId: "a" } }), true);
  assert.equal(isSubAgentEvent({ type: "assistant.turn_start", data: { turnId: "1" } }), false);
  assert.equal(isSubAgentEvent(null), false);
});

test("MainTurn follows the main agent's turn and ignores background sub-agents", () => {
  const turn = new MainTurn();
  assert.equal(turn.running, false);
  turn.observe({ type: "user.message", data: { content: "go" } });
  assert.equal(turn.running, true);
  // The main loop goes idle while its background sub-agent keeps working.
  turn.observe({ type: "assistant.idle", ephemeral: true, data: {} });
  assert.equal(turn.running, false);
  turn.observe(sub("user.message", { content: "audit" }));
  turn.observe(sub("assistant.turn_start", { parentToolCallId: "tc" }));
  turn.observe(sub("tool.execution_start", { parentToolCallId: "tc" }));
  assert.equal(turn.running, false);
  turn.observe({ type: "assistant.turn_start", data: { turnId: "2" } });
  assert.equal(turn.running, true);
  turn.observe(sub("assistant.idle"));
  assert.equal(turn.running, true);
  turn.observe({ type: "session.idle", ephemeral: true, data: {} });
  assert.equal(turn.running, false);
});

function interruptHarness(messages, { consume = true } = {}) {
  const calls = [];
  const inFlight = new InFlightMessages();
  return {
    calls,
    deps: {
      getJson: async () => ({ messages }),
      post: async (method, path, body) => { calls.push(["ack", body.ids]); return true; },
      session: {
        abort: async () => { calls.push(["abort"]); },
        send: async (options) => {
          calls.push(["send", options.mode]);
          if (consume) inFlight.observe({
            type: "user.message", data: { source: DELIVERY_SOURCE, transformedContent: options.prompt },
          });
        },
      },
      inFlight,
    },
  };
}

const exactMessage = (id, kind = "prompt") => ({
  id, kind, sender: "peer", body: `input ${id}`, delivery: "steer",
  exact_session: true, original_session_id: "s",
});

function exactHarness(messages, options) {
  const { calls, deps } = interruptHarness(messages, options);
  const state = { sessionId: "s", nativeSessionId: "s", registered: true };
  let native = "s";
  deps.session.rpc = { metadata: { snapshot: async () => ({ sessionId: native }) } };
  deps.isCurrent = () => state.registered && state.sessionId === "s" && state.nativeSessionId === "s";
  deps.log = (message) => calls.push(["held", message]);
  const rollover = () => { native = "successor"; adoptSessionId(state, native); };
  return { calls, deps, state, rollover };
}

for (const kind of ["prompt", "notify"]) {
  test(`an in-flight exact ${kind} poll cannot deliver after native rollover`, async () => {
    const message = exactMessage(1, kind);
    const { calls, deps, rollover } = exactHarness([message]);
    deps.getJson = async () => { rollover(); return { messages: [message] }; };
    assert.deepEqual(await drainInbox("s", deps), []);
    assert.equal(calls.filter(([type]) => type === "send" || type === "ack").length, 0);
    assert.equal(calls[0][0], "held");
  });

  test(`a preceding awaited SDK send fences the later exact ${kind}`, async () => {
    const { calls, deps, rollover } = exactHarness([exactMessage(1), exactMessage(2, kind)]);
    deps.session.send = async () => {
      calls.push(["send"]);
      deps.inFlight.observe(recorded(exactMessage(1)));
      rollover();
    };
    assert.deepEqual(await drainInbox("s", deps), [1]);
    assert.equal(calls.filter(([type]) => type === "send").length, 1);
    assert.deepEqual(calls.at(-1), ["ack", [1]]);
  });
}

test("registration fallback cannot restore the original exact native context", async () => {
  const { calls, deps, state, rollover } = exactHarness([exactMessage(1)]);
  const register = serializedRegister(state, async (id) => id === "s" ? true : "rejected");
  await register();
  rollover();
  await register();
  assert.equal(state.sessionId, "s");
  assert.equal(state.registered, true);
  assert.equal(state.nativeSessionId, "successor");
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.equal(calls.filter(([type]) => type === "send").length, 0);
  await register.close();
});

test("actual SDK metadata fences an exact message even before a rollover event arrives", async () => {
  const { calls, deps } = exactHarness([exactMessage(1)]);
  deps.session.rpc.metadata.snapshot = async () => ({ sessionId: "successor" });
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.equal(calls.filter(([type]) => type === "send" || type === "ack").length, 0);
});

test("rollover during an abort holds exact interrupted input and its pending replay", async () => {
  const interrupt = { ...exactMessage(5), delivery: "interrupt" };
  const { calls, deps, rollover } = exactHarness([interrupt]);
  const earlier = exactMessage(4);
  deps.inFlight.sent(earlier);
  deps.session.abort = async () => { calls.push(["abort"]); rollover(); };
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.equal(calls.filter(([type]) => type === "send" || type === "ack").length, 0);
  assert.deepEqual(deps.inFlight.takeBefore(5), [earlier]);
});

test("rollover during an earlier replay fences the next replay and interrupt", async () => {
  const interrupt = { ...exactMessage(5), delivery: "interrupt" };
  const { calls, deps, rollover } = exactHarness([interrupt]);
  deps.inFlight.sent(exactMessage(3));
  const earlier = exactMessage(4);
  deps.inFlight.sent(earlier);
  deps.session.send = async () => { calls.push(["send"]); rollover(); };
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.equal(calls.filter(([type]) => type === "send").length, 1);
  assert.deepEqual(deps.inFlight.takeBefore(5).map((row) => row.id), [3, 4]);
  assert.equal(calls.filter(([type]) => type === "ack").length, 0);
});

test("exact delivery requires raw native provenance and the public metadata observer", async () => {
  for (const change of ["missing-id", "wrong-id", "missing-rpc"]) {
    const message = exactMessage(1);
    const { calls, deps } = exactHarness([message]);
    if (change === "missing-id") delete message.original_session_id;
    if (change === "wrong-id") message.original_session_id = "other";
    if (change === "missing-rpc") delete deps.session.rpc;
    assert.deepEqual(await drainInbox("s", deps), []);
    assert.equal(calls.filter(([type]) => type === "send" || type === "ack").length, 0);
  }
});

for (const failure of ["metadata", "send"]) {
  for (const failedId of [1, 2]) {
    test(`replay retains its unconsumed batch after ${failure} rejects at ${failedId}`, async () => {
      const interrupt = { ...exactMessage(5), delivery: "interrupt" };
      const earlier = [1, 2, 3].map((id) => exactMessage(id));
      const { calls, deps } = exactHarness(earlier, { consume: false });
      assert.deepEqual(await drainInbox("s", deps), [1, 2, 3]);
      assert.equal(calls.some(([type]) => type === "ack"), false);
      calls.length = 0;
      deps.getJson = async () => ({ messages: [interrupt] });
      let metadataCalls = 0;
      const sent = [];
      deps.session.rpc.metadata.snapshot = async () => {
        metadataCalls++;
        if (failure === "metadata" && metadataCalls === failedId + 1) {
          throw new Error("metadata unavailable");
        }
        return { sessionId: "s" };
      };
      deps.session.send = async (options) => {
        const id = Number(/msg-id="(\d+)"/.exec(options.prompt)[1]);
        if (failure === "send" && id === failedId) throw new Error("SDK rejected");
        sent.push(id);
        deps.inFlight.observe(recorded(exactMessage(id)));
      };
      assert.deepEqual(await drainInbox("s", deps), []);
      assert.deepEqual([...deps.inFlight.pending.keys()].sort(),
        [...earlier.slice(failedId - 1).map((m) => m.id), 5]);
      assert.deepEqual(calls.filter(([type]) => type === "ack"),
        failedId === 2 ? [["ack", [1]]] : []);
      assert.ok(calls.some(([type, message]) => type === "held" && /deliver failed/.test(message)));

      const before = [...sent];
      deps.session.rpc.metadata.snapshot = async () => ({ sessionId: "s" });
      assert.deepEqual(await drainInbox("s", deps), []);
      assert.deepEqual(sent, before, "unknown original effects cannot authorize another replay");
    });
  }
}

test("an ambiguous legacy replay retains its inputs without a second interrupt effect", async () => {
  const { deps } = interruptHarness([{ id: 5, delivery: "interrupt" }]);
  for (const id of [1, 2, 3]) deps.inFlight.sent({ id });
  deps.session.send = async () => { throw new Error("SDK rejected"); };
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.deepEqual([...deps.inFlight.pending.keys()].sort(), [1, 2, 3, 5]);
  const sent = [];
  deps.session.send = async (options) => {
    const id = Number(/msg-id="(\d+)"/.exec(options.prompt)[1]);
    sent.push(id);
    deps.inFlight.observe(recorded({ id }));
  };
  assert.deepEqual(await drainInbox("s", deps), []);
  assert.deepEqual(sent, []);
  assert.deepEqual([...deps.inFlight.pending.keys()].sort(), [1, 2, 3, 5]);
});

for (const consumedId of [1, 2]) {
  test(`consumed input ${consumedId} is not replayed after an awaited metadata observation`, async () => {
    const earlier = [1, 2, 3].map((id) => exactMessage(id));
    const { deps } = exactHarness(earlier, { consume: false });
    assert.deepEqual(await drainInbox("s", deps), [1, 2, 3]);
    deps.getJson = async () => ({ messages: [{ ...exactMessage(5), delivery: "interrupt" }] });
    let metadataCalls = 0;
    deps.session.rpc.metadata.snapshot = async () => {
      if (++metadataCalls === consumedId + 1) {
        deps.inFlight.observe(recorded(exactMessage(consumedId)));
        if (consumedId === 1) {
          for (let id = 100; id <= 150; id++) deps.inFlight.observe(recorded(exactMessage(id)));
          assert.equal(deps.inFlight.consumed.has(consumedId), false);
        }
      }
      return { sessionId: "s" };
    };
    const sent = [];
    deps.session.send = async (options) => {
      const id = Number(/msg-id="(\d+)"/.exec(options.prompt)[1]);
      sent.push(id);
      deps.inFlight.observe(recorded(exactMessage(id)));
    };
    assert.deepEqual(await drainInbox("s", deps), [5]);
    assert.deepEqual(sent, [1, 2, 3, 5].filter((id) => id !== consumedId));
    assert.equal(deps.inFlight.pending.size, 0);
  });
}

test("consumed later input is not replayed after an earlier awaited SDK send", async () => {
  const earlier = [1, 2, 3].map((id) => exactMessage(id));
  const { deps } = exactHarness(earlier, { consume: false });
  assert.deepEqual(await drainInbox("s", deps), [1, 2, 3]);
  deps.getJson = async () => ({ messages: [{ ...exactMessage(5), delivery: "interrupt" }] });
  const sent = [];
  deps.session.send = async (options) => {
    const id = Number(/msg-id="(\d+)"/.exec(options.prompt)[1]);
    sent.push(id);
    deps.inFlight.observe(recorded(exactMessage(id)));
    if (id === 1) deps.inFlight.observe(recorded(exactMessage(2)));
  };
  assert.deepEqual(await drainInbox("s", deps), [5]);
  assert.deepEqual(sent, [1, 3, 5]);
  assert.equal(deps.inFlight.pending.size, 0);
});

for (const boundary of ["poll", "first-metadata", "final-metadata", "abort", "replay-send", "SDK-send"]) {
  test(`ACK failure redelivery fences consumption during ${boundary}`, async () => {
    const message = { ...exactMessage(5),
      delivery: ["abort", "replay-send"].includes(boundary) ? "interrupt" : "steer" };
    const { deps } = exactHarness([message]);
    const sent = [], acknowledged = [];
    let failedAck = false;
    const consume = () => {
      deps.inFlight.observe(recorded(message));
      for (let id = 100; id <= 150; id++) deps.inFlight.observe(recorded(exactMessage(id)));
      assert.equal(deps.inFlight.consumed.has(message.id), false);
    };
    deps.post = async (_method, _path, body) => {
      if (!failedAck) {
        failedAck = true;
        throw new Error("inbox ACK did not commit");
      }
      acknowledged.push(body.ids);
      return true;
    };
    deps.session.send = async (options) => {
      sent.push(Number(/msg-id="(\d+)"/.exec(options.prompt)[1]));
      if (!failedAck || boundary === "SDK-send") consume();
    };
    await assert.rejects(drainInbox("s", deps), /ACK did not commit/);
    assert.equal(deps.inFlight.consumptionObservers.size, 0);
    if (boundary === "poll") {
      deps.getJson = async () => { consume(); return { messages: [message] }; };
    } else if (boundary.endsWith("metadata")) {
      let snapshots = 0;
      deps.session.rpc.metadata.snapshot = async () => {
        if (++snapshots === (boundary === "first-metadata" ? 1 : 2)) consume();
        return { sessionId: "s" };
      };
    } else if (boundary === "abort") {
      deps.session.abort = async () => consume();
    } else if (boundary === "replay-send") {
      deps.inFlight.sent(exactMessage(4));
      deps.session.send = async (options) => {
        sent.push(Number(/msg-id="(\d+)"/.exec(options.prompt)[1]));
        consume();
      };
    }
    assert.deepEqual(await drainInbox("s", deps), [5]);
    assert.equal(sent.filter((id) => id === 5).length, 1);
    assert.deepEqual(acknowledged, [[5]]);
    assert.equal(deps.inFlight.pending.has(5), false);
    assert.equal(deps.inFlight.consumptionObservers.size, 0);
  });
}

for (const listed of [true, false]) {
  test(`ACK failure keeps consumed exact input held after rollover (${listed ? "listed" : "absent"})`, async () => {
    const message = exactMessage(5);
    const { calls, deps, rollover } = exactHarness([message]);
    deps.post = async () => { throw new Error("inbox ACK did not commit"); };
    await assert.rejects(drainInbox("s", deps), /ACK did not commit/);
    calls.length = 0;
    deps.getJson = async () => {
      deps.inFlight.observe(recorded(message));
      rollover();
      return { messages: listed ? [message] : [] };
    };
    deps.post = async () => { throw new Error("changed native cannot ACK"); };
    assert.deepEqual(await drainInbox("s", deps), []);
    assert.equal(calls.filter(([type]) => type === "send").length, 0);
    assert.equal(deps.inFlight.consumptionObservers.size, 0);
  });
}

test("active consumption observation ignores nested input and closes after a poll failure", async () => {
  const { deps } = exactHarness([exactMessage(5)]);
  const observation = deps.inFlight.watchConsumption();
  observation.select([5]);
  deps.inFlight.observe({ ...recorded(exactMessage(5)), agentId: "child" });
  assert.equal(observation.has(5), false);
  deps.inFlight.observe(recorded(exactMessage(5)));
  for (let id = 100; id <= 150; id++) deps.inFlight.observe(recorded(exactMessage(id)));
  assert.equal(observation.has(5), true);
  assert.equal(observation.has(150), false);
  observation.close();
  deps.getJson = async () => { throw new Error("poll unavailable"); };
  await assert.rejects(drainInbox("s", deps), /poll unavailable/);
  assert.equal(deps.inFlight.consumptionObservers.size, 0);
});

test("legacy alias-following messages keep their delivery behavior across a rollover", async () => {
  const message = { id: 1, sender: "peer", body: "legacy" };
  const { calls, deps, rollover } = exactHarness([message]);
  deps.getJson = async () => { rollover(); return { messages: [message] }; };
  assert.deepEqual(await drainInbox("s", deps), [1]);
  assert.deepEqual(calls, [["send", "immediate"], ["ack", [1]]]);
});

test("an interrupt to a session whose main turn is idle never aborts (background sub-agents survive)", async () => {
  const { calls, deps } = interruptHarness([{ id: 5, sender: "a", body: "x", delivery: "interrupt" }]);
  deps.inFlight.sent({ id: 4, sender: "a", body: "earlier" });
  const mainTurn = new MainTurn(); // idle: only background sub-agents run
  assert.deepEqual(await drainInbox("s", { ...deps, mainTurn }), [5]);
  assert.deepEqual(calls, [["send", "immediate"], ["ack", [5]]]);
});

test("an interrupt aborts a running main turn, then re-sends confirmed queued messages", async () => {
  const { calls, deps } = interruptHarness([{ id: 5, sender: "a", body: "x", delivery: "interrupt" }]);
  deps.inFlight.sent({ id: 4, sender: "a", body: "earlier" });
  const mainTurn = new MainTurn();
  mainTurn.observe({ type: "assistant.turn_start", data: { turnId: "1" } });
  assert.deepEqual(await drainInbox("s", { ...deps, mainTurn }), [5]);
  assert.deepEqual(calls, [["abort"], ["send", "immediate"], ["send", "immediate"], ["ack", [4, 5]]]);
});

test("a second interrupt in a batch never aborts the turn the first one started", async () => {
  const { calls, deps } = interruptHarness([
    { id: 5, sender: "a", body: "x", delivery: "interrupt" },
    { id: 6, sender: "a", body: "y", delivery: "interrupt" },
  ]);
  const mainTurn = new MainTurn();
  // The first interrupt's send starts a main turn before the second is planned.
  deps.session.send = async (options) => {
    calls.push(["send", options.mode]);
    deps.inFlight.observe({
      type: "user.message", data: { source: DELIVERY_SOURCE, transformedContent: options.prompt },
    });
    mainTurn.observe({ type: "user.message", data: {} });
  };
  assert.deepEqual(await drainInbox("s", { ...deps, mainTurn }), [5, 6]);
  assert.deepEqual(calls, [["send", "immediate"], ["send", "immediate"], ["ack", [5, 6]]]);
});

test("renderDeliveredPrompt escapes attribute values", () => {
  const rendered = renderDeliveredPrompt({
    id: 1,
    sender: '"><script>',
    body: "hi",
  });
  assert.ok(!rendered.includes('sender="\"><script>"'));
  assert.match(rendered, /from="&quot;&gt;&lt;script&gt;"/);
});

test("escAttr escapes the reserved XML characters", () => {
  assert.equal(escAttr(`&"<>`), "&amp;&quot;&lt;&gt;");
  assert.equal(escAttr(null), "");
  assert.equal(escAttr(undefined), "");
});

test("status-check without reply-to asks for an inline answer", () => {
  const inline = renderDeliveredPrompt({ id: 8, sender: "bridge-ui", body: "status?", kind: "status-check" });
  assert.ok(inline.includes(STATUS_CHECK_INLINE_GUIDANCE));
  assert.ok(!inline.includes("send <reply-to>"));
  const routed = renderDeliveredPrompt({ id: 9, sender: "a", body: "status?", kind: "status-check", reply_to: "wt-a" });
  assert.ok(routed.includes("send <reply-to>"));
});

test("an ordinary prompt with reply-to tells the receiver reply-to is the routable address", () => {
  const routed = renderDeliveredPrompt({ id: 12, sender: "wt-sender", body: "do the thing", reply_to: "wt-sender" });
  assert.ok(routed.includes(PROMPT_REPLY_GUIDANCE));
  assert.ok(routed.includes("send <reply-to>"));
});

test("an ordinary prompt with no reply-to carries no reply guidance (nothing to route to)", () => {
  const unrouted = renderDeliveredPrompt({ id: 13, sender: "bridge-ui", body: "do the thing" });
  assert.ok(!unrouted.includes(PROMPT_REPLY_GUIDANCE));
});

function recorded(msg) {
  return {
    type: "user.message",
    data: { source: DELIVERY_SOURCE, content: "Message from a (via agent-bridge)", transformedContent: renderDeliveredPrompt(msg) },
  };
}

test("consumedMessageId reads our envelope's msg-id and ignores other user turns", () => {
  assert.equal(consumedMessageId(recorded({ id: 41, sender: "a", body: "x" })), 41);
  assert.equal(consumedMessageId({ type: "user.message", data: { source: "user", content: "hi" } }), null);
  assert.equal(consumedMessageId({ type: "assistant.message", data: {} }), null);
});

test("an interrupt re-sends exactly the older messages the CLI has not recorded", () => {
  const inFlight = new InFlightMessages();
  const a = { id: 1, sender: "a", body: "seen" };
  const b = { id: 2, sender: "a", body: "queued" };
  const c = { id: 3, sender: "a", body: "steered" };
  for (const m of [a, b, c]) inFlight.sent(m);
  inFlight.observe(recorded(a)); // the CLI already took message 1
  assert.deepEqual(inFlight.takeBefore(4).map((m) => m.id), [2, 3]);
  assert.deepEqual(inFlight.takeBefore(4), []); // taken once
});

test("controlPlan applies only a mode change to a mode the CLI knows", () => {
  assert.deepEqual(controlPlan({ id: 1, kind: "control:set-mode", body: "autopilot" }),
    { action: "set-mode", mode: "autopilot" });
  assert.deepEqual(controlPlan({ id: 2, kind: "control:set-mode", body: " interactive " }),
    { action: "set-mode", mode: "interactive" });
  assert.equal(controlPlan({ id: 3, kind: "control:set-mode", body: "yolo" }).action, "skip");
  assert.equal(controlPlan({ id: 4, kind: "control:reboot", body: "now" }).action, "skip");
  assert.equal(controlPlan({ id: 5, kind: "prompt", body: "autopilot" }).action, "skip");
});

test("modeApplied is false only when the CLI says the mode wasn't applied", () => {
  assert.equal(modeApplied({ status: "applied", modelChanged: false }), true);
  assert.equal(modeApplied({ status: "applied", modelChanged: false, modeApplied: true }), true);
  assert.equal(modeApplied({ status: "rejected", modelChanged: false, modeApplied: false }), false);
  assert.equal(modeApplied(undefined), false);
});

test("an inbox delivery is acked under the id it was fetched for, even across a rename", async () => {
  const state = { sessionId: "placeholder" };
  let finishSend;
  const posts = [];
  const inFlight = new InFlightMessages();
  const pending = drainInbox(state.sessionId, {
    getJson: async (path) => ({ path, messages: [{ id: 1, sender: "a", body: "x", delivery: "queue" }] }),
    post: async (method, path, body) => { posts.push([path, body]); return true; },
    session: { send: () => new Promise((resolve) => {
      finishSend = () => { inFlight.observe(recorded({ id: 1 })); resolve(); };
    }) },
    inFlight,
  });
  await tick();
  state.sessionId = "resumed";  // a resume renamed the session while the send was awaited
  finishSend();
  assert.deepEqual(await pending, [1]);
  assert.deepEqual(posts, [["/api/v1/live-sessions/placeholder/messages/ack", { ids: [1] }]]);
});

test("a control is acked under the id it was claimed for, even across a rename", async () => {
  const state = { sessionId: "placeholder" };
  let finishSet;
  const posts = [];
  const pending = drainControls(state.sessionId, {
    getJson: async () => ({ messages: [{ id: 7, kind: "control:set-mode", body: "autopilot" }] }),
    post: async (method, path, body) => { posts.push([path, body]); return true; },
    session: { rpc: { mode: { set: () => new Promise((resolve) => { finishSet = resolve; }) } } },
  });
  await tick();
  state.sessionId = "resumed";
  finishSet({ modeApplied: true });
  await pending;
  assert.deepEqual(posts, [["/api/v1/live-sessions/placeholder/controls/ack", { ids: [7], applied: true }]]);
});

test("a history replay control is applied by replaying, and rejected when it can't be", async () => {
  const { drainControls: drain } = await import("../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/delivery.mjs");
  for (const [replayHistory, applied] of [[async () => true, true], [async () => false, false],
                                           [async () => { throw new Error("no transcript"); }, false],
                                           [null, false]]) {
    const posts = [];
    const replayed = [];
    await drain("s1", {
      getJson: async () => ({ messages: [{ id: 3, kind: "control:replay-history", body: "" }] }),
      post: async (method, path, body) => { posts.push([path, body]); return true; },
      session: {},
      replayHistory: replayHistory && (async (sid) => { replayed.push(sid); return replayHistory(sid); }),
    });
    assert.deepEqual(posts, [["/api/v1/live-sessions/s1/controls/ack", { ids: [3], applied }]]);
    if (replayHistory) assert.deepEqual(replayed, ["s1"]);
  }
});

test("transcriptTail keeps the newest represented events with their ids and times", async () => {
  const { transcriptTail } = await import("../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/delivery.mjs");
  const lines = [
    '{"type":"user.message","id":"a"', // a torn first line (the read started mid-line)
    JSON.stringify({ type: "user.message", id: "u1", data: { content: "hi" }, timestamp: "2026-10-09T01:00:00.000Z" }),
    JSON.stringify({ type: "session.info", id: "x", data: {} }),
    JSON.stringify({ type: "assistant.message", id: "m1", data: { content: "a" }, agentId: "sub-1" }),
    JSON.stringify({ type: "assistant.message", id: "m2", data: { content: "b" } }),
    "",
  ].join("\n");
  const types = new Set(["user.message", "assistant.message"]);
  const all = transcriptTail(lines, types);
  assert.deepEqual(all.map((e) => e.id), ["u1", "m1", "m2"]);
  assert.equal(all[0].timestamp, Date.parse("2026-10-09T01:00:00.000Z") / 1000);
  assert.equal(all[1].agentId, "sub-1");
  assert.deepEqual(transcriptTail(lines, types, 2).map((e) => e.id), ["m1", "m2"]);
});
