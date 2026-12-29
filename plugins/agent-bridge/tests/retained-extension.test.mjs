import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import * as path from "node:path";
import * as delivery from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/delivery.mjs";
import * as retained from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/retained-delivery.mjs";
import * as questions from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/questions.mjs";
import * as deliveryState from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/delivery-state.mjs";
import { isRemoteDriverSource, selectedLoadout } from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/remote-driver.mjs";
import { createSessionDriver } from "../../agent-remote-driver/extensions/agent-remote-driver/session-driver.mjs";
import { createHeadedAdapter } from "../../../libs/copilot-driver-core/src/agent_remote_driver/headed/acp-adapter.mjs";
import { headedDeliverySession } from "../../../libs/copilot-driver-core/src/agent_remote_driver/headed/connection.mjs";

const settle = () => new Promise((resolve) => setImmediate(resolve));
async function consumeLegacy(f) {
  for (const [index, send] of f.sends.entries()) {
    f.handlers[0]({
      id: `native-input-${index}`, type: "user.message", sessionId: f.nativeSession.sessionId,
      data: { source: "agent-bridge", transformedContent: send.prompt, turnId: `native-turn-${index}` },
    });
  }
  f.poll.fn();
  await settle();
}
const source = readFileSync(new URL("../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs", import.meta.url), "utf8");
const driverSource = readFileSync(new URL(
  "../../agent-remote-driver/extensions/agent-remote-driver/driver-extension.mjs", import.meta.url,
), "utf8");

async function load(selected, version = 50, {
  exact = false, nativeId = "native-a", driver = false, headed = false, headedRefused = false,
  snapshot, send, muted = false, eventFailure, compatible = selected === "1" || driver || headed,
  historyReplay = false,
  fencedEvents = true,
  historyResponse = { replay_accepted: true, ingested: 1 },
  historyProbeFailure = false,
  historyText, historySkippedBytes = 0, historyShortRead = false,
  autoPoll = true, initialSessionId = "native-a", inboxMessages,
  tokenInitiallyMissing = false,
  retainedReceipts, legacyAck, legacyPoll, legacyControls = [], modeSet, composeDriver = false,
  joinFailure, activationEffects = [], composeHeaded = false, retainedMessages,
  liveConnector = false, liveExtensions = [],
} = {}) {
  const calls = [], sends = [], logs = [], timers = [], handlers = [], driverSends = [], headedSends = [];
  const headedUpdates = [];
  const deferred = [];
  const shutdowns = new Map();
  const controlStarts = new Set();
  const legacyAcked = new Set();
  const registeredSessions = new Set();
  let closed = 0;
  let consumer;
  let joined;
  let joins = 0;
  let liveReads = 0;
  let driverOptions;
  let headedAdapter;
  const driverDescriptors = [], driverEvents = [];
  let eventPosts = 0;
  let bridgeReady = !tokenInitiallyMissing;
  let compatibleReady = compatible;
  let healthProbeMode = null;
  let replayProbeRetry;
  let now = Date.now();
  const endpointState = {
    base: "http://127.0.0.1:9280", token: bridgeReady ? "synthetic-secret" : null,
  };
  const session = {
    sessionId: "native-a", on: (handler) => {
      handlers.push(handler);
      return () => { handlers.splice(handlers.indexOf(handler), 1); };
    },
    log: async (message) => logs.push(message),
    send: async (options) => { sends.push(options); return send ? send(options) : "sdk-message-a"; },
    getEvents: async () => [],
    abort: async () => {},
    close() { assert.fail("Closing the Bridge client must not close native"); },
    rpc: {
      ...(liveConnector ? {
        plugins: { list: () => assert.fail("Executing-origin validation must not inspect installer records") },
        extensions: { list: async () => { liveReads++; return { extensions: [
          { id: "plugin:copilot-driver-headed:copilot-driver-headed", name: "copilot-driver-headed",
            source: "plugin", status: "running", pid: 102 },
          ...liveExtensions,
        ] }; } },
      } : {}),
      mode: { set: modeSet || (async () => ({ modeApplied: true })) },
      metadata: { snapshot: snapshot || (async () => ({
      sessionId: nativeId, workingDirectory: process.cwd(),
    })) } },
  };
  const binding = { installation: "synthetic-installation", epoch: 1 };
  const call = async (method, route, body, options) => {
    if (options?.expectedBase !== undefined && endpointState.base !== options.expectedBase) {
      throw new Error("synthetic endpoint moved");
    }
    calls.push({ method, route, body, base: endpointState.base });
    if (route === "/health" && (healthProbeMode === "fail" || healthProbeMode === "fail-once")) {
      if (healthProbeMode === "fail-once") healthProbeMode = null;
      return { ok: false, status: 503, json: async () => ({}) };
    }
    if (route === "/health" && healthProbeMode === "move") {
      endpointState.base = "http://127.0.0.1:9281";
      healthProbeMode = null;
    }
    if (method === "POST" && route === "/api/v1/live-sessions") {
      registeredSessions.add(body.session_id);
    }
    if (route.endsWith("/events") && ++eventPosts === 1 && eventFailure) {
      if (eventFailure === "throw") throw new Error("synthetic event POST reply lost");
      if (typeof eventFailure === "function") return eventFailure();
      return { ok: false, status: 503, json: async () => ({}) };
    }
    let result = {};
    if (route === "/health") result = {
      protocol_version: version, capabilities: {
        ...(compatibleReady ? { compatible_native_inbox: 1, native_consumption_inbox: 1,
          ...(liveConnector ? { portable_inbox: 1, readonly_plugin_controls: 1 } : {}) } : {}),
        ...(fencedEvents === false ? {} : { live_event_producer: fencedEvents === true ? 1 : fencedEvents }),
      },
    };
    else if (route.endsWith("/events?replay=true")) result = { session_id: nativeId, ...historyResponse };
    else if (route.includes("/recovery?")) result = {
      messages: structuredClone((retainedReceipts ?? []).filter((row) => row.stage !== "consumed")),
      next_after: null,
    };
    else if (route.endsWith("/negotiate")) result = {
      contract: "retained-inbox-v1", binding, expected_incarnation: null,
      ...(historyReplay ? { message_base: 1 } : {}),
    };
    else if (route.endsWith("/enroll")) {
      consumer = body.consumer;
      result = { contract: "retained-inbox-v1", binding, expected_incarnation: null };
    } else if (route.endsWith("/disposition")) {
      const begin = body.state === "started" && !controlStarts.has(body.message_id);
      if (begin) controlStarts.add(body.message_id);
      result = { ...body, begin };
    } else if (route.endsWith("/poll")) result = {
      contract: "retained-inbox-v1", binding, consumer,
      messages: retainedReceipts?.some((row) => row.stage !== "offered") ? [] : (retainedMessages ?? [{
        id: 1, body: "synthetic message", sender: "peer", kind: "prompt",
        delivery: "steer", handoff_id: "handoff-a", handoff_stage: "offered", consumer,
        ...(historyReplay ? {
          body: "", kind: "control:replay-history", control: true,
          message_contract: {
            base_version: 1, type: "control:replay-history", type_version: 1, requires: [],
            message_id: 1, session_id: nativeId, receiver_incarnation: consumer.incarnation, sender: "peer",
          },
        } : {}),
      }]).filter((message) => !legacyAcked.has(message.id)).map((message) => ({
        ...message, consumer: message.consumer ?? consumer,
      })),
    };
    else if (route.endsWith("/begin")) result = { begin: true };
    else if (route.endsWith("/outcome")) {
      const original = retainedReceipts?.find((row) => row.message_id === body.message_id);
      if (original && original.stage !== "consumed") {
        original.stage = body.outcome;
        if (body.outcome === "consumed") original.consumed_at = 4;
      }
      result = { stage: original?.stage ?? body.outcome };
    }
    else if (route.includes("/messages?")) result = {
      messages: (inboxMessages ?? [{
        id: 1, body: "legacy body", sender: "peer", kind: "prompt", delivery: "steer",
        ...(exact ? { exact_session: true, original_session_id: "native-a" } : {}),
      }]).filter((message) => !legacyAcked.has(message.id)),
    };
    else if (route.endsWith("/messages/ack")) {
      if (legacyAck && !legacyAck(body)) return { ok: false, status: 503 };
      for (const id of body.ids) legacyAcked.add(id);
      if (inboxMessages) {
        for (let index = inboxMessages.length - 1; index >= 0; index--) {
          if (body.ids.includes(inboxMessages[index].id)) inboxMessages.splice(index, 1);
        }
      }
    }
    else if (route.endsWith("/controls")) result = { messages: legacyControls.splice(0) };
    if (route.includes("/messages?") && legacyPoll) result = await legacyPoll(result);
    return { ok: true, status: 200, json: async () => result };
  };
  const context = vm.createContext({
    __nativeConnector: liveConnector ? {
      sessionId: nativeId, cwd: process.cwd(), bridgePluginRoot: process.cwd(),
      driverPluginRoot: process.cwd(), connectorPluginRoot: process.cwd(),
    } : undefined,
    __createDeliverySession: (native) => {
      if (!composeHeaded) return native;
      headedAdapter = createHeadedAdapter(native, {
        cwd: process.cwd(), startupPrompt: "original seed",
        emit: (message) => headedUpdates.push(message),
      });
      return headedDeliverySession(native, headedAdapter);
    },
    Date: class extends Date { static now() { return now; } },
    process: {
      env: { SESSION_ID: initialSessionId, AGENT_BRIDGE_RETAINED_INBOX: selected,
        ...(muted ? { AGENT_BRIDGE_DELIVERY: "0" } : {}),
        ...(headed ? { COPILOT_DRIVER_HEADED_CLIENT: "synthetic-selected-core" } : {}),
        ...(liveConnector ? {
          AGENT_BRIDGE_REMOTE_DRIVER_ROOT: process.cwd(), AGENT_BRIDGE_NATIVE_SESSION_ID: nativeId,
          AGENT_BRIDGE_RECEIVING_PLUGIN_ROOT: process.cwd(),
          AGENT_BRIDGE_PORTABLE_ATTEMPT: "11111111-1111-4111-8111-111111111111",
        } : {}),
        ...(driver ? {
          AGENT_BRIDGE_REMOTE_DRIVER_ROOT: process.cwd(), AGENT_BRIDGE_NATIVE_SESSION_ID: "native-a",
          AGENT_BRIDGE_DRIVER_OWNER: "synthetic-launch",
        } : {}) },
      cwd: () => process.cwd(),
      pid: 102,
      ppid: 101,
      stderr: { write: (line) => logs.push(line) },
      once: (name, callback) => shutdowns.set(name, callback),
      on: (name, callback) => shutdowns.set(name, callback),
    },
    fetch: () => { throw new Error("real network forbidden"); },
    setInterval: (fn, ms) => { timers.push({ fn, ms }); return { unref() {} }; },
    clearInterval: () => {},
    setTimeout: (fn, ms) => {
      if (historyProbeFailure && ms > 0) {
        replayProbeRetry = () => { now += ms; fn(); };
        return { unref() {} };
      }
      if (ms !== 0) return setTimeout(fn, ms);
      const task = { fn, cancelled: false, unref() {} };
      deferred.push(task);
      return task;
    },
    clearTimeout: (task) => {
      if (deferred.includes(task)) task.cancelled = true;
      else clearTimeout(task);
    },
    Buffer,
  });
  const dependencies = {
    "node:fs": {
      existsSync: (file) => file.endsWith("auth.yaml"),
      readFileSync: () => "token: synthetic-secret",
      mkdirSync: () => {},
      unlinkSync: () => {},
    },
    "node:fs/promises": { open: async () => {
      if (!historyReplay) throw new Error("real transcript reads forbidden");
      const transcript = historyText ?? (JSON.stringify({
        id: "history-one", type: "assistant.message", data: { content: "represented history" },
        timestamp: "2026-01-01T00:00:00.125Z",
      }) + "\n");
      return {
        stat: async () => ({ size: Buffer.byteLength(transcript) + historySkippedBytes }),
        read: async (buffer, offset, length, start) => {
          assert.equal(offset, 0);
          assert.equal(length, buffer.length);
          assert.equal(start, historySkippedBytes
            ? Buffer.byteLength(transcript) + historySkippedBytes - delivery.REPLAY_MAX_BYTES : 0);
          if (historySkippedBytes) buffer.fill(32);
          const written = buffer.write(transcript);
          return { bytesRead: historySkippedBytes ? length : written - Number(historyShortRead) };
        },
        close: async () => {
          if (historyProbeFailure) {
            healthProbeMode = "fail-once";
            now += 60_001;
          }
        },
      };
    } },
    "node:path": path,
    "node:os": { homedir: () => "/synthetic-home" },
    "@microsoft/copilot-sdk": { approveAll: () => {} },
    "@microsoft/copilot-sdk/extension": {
      joinSession: async (config) => {
        activationEffects.push("join");
        joins++;
        if (joinFailure) throw joinFailure;
        joined = config;
        return session;
      },
    },
    "./driver-server.mjs": {
      MAX_SSE_CLIENTS: 16,
      createDriverServer: (options) => {
        activationEffects.push("driver-server");
        driverOptions = options;
        return {
          control: {
            snapshot: () => ({ controlProtocol: 2, instanceId: "synthetic-instance" }),
            markReady() {},
            observe: (event) => driverEvents.push(event),
            suspend: () => assert.fail("composed native observation must remain available"),
          },
          listen: async () => 43123,
        };
      },
    },
    "./session-driver.mjs": { createSessionDriver },
    "./discovery.mjs": {
      discoveryDir: () => "/synthetic-driver",
      descriptorPath: (sid) => `/synthetic-driver/${sid}.json`,
      generateToken: () => "synthetic-driver-token",
      buildDescriptor: (options) => options,
      writeDescriptorAtomic: (_file, descriptor) => driverDescriptors.push(descriptor),
    },
    "./registry.mjs": {
      sweepStale: () => { activationEffects.push("sweep"); return { removed: [] }; },
    },
    "./lifecycle.mjs": {
      boundedRetry: (operation) => operation(),
      installSignalCleanup() {},
      createIntervalTimer: (fn, ms) => ({ start: () => timers.push({ fn, ms }) }),
    },
    "./service-startup.mjs": {
      ensureInstalledService: async () => {
        activationEffects.push("ensure");
        return { state: "ready" };
      },
    },
    "./delivery.mjs": delivery,
    "./retained-delivery.mjs": retained,
    "./questions.mjs": questions,
    "./delivery-state.mjs": deliveryState,
    "./remote-driver.mjs": {
      isRemoteDriverSource,
      selectedLoadout,
      createHeadedDriverSession: async (native, options) => {
        assert.equal(headed, true);
        assert.equal(options.declaration, "synthetic-selected-core");
        assert.equal(options.nativePid, 101);
        assert.equal(options.cwd, process.cwd());
        if (driver) {
          assert.equal(options.pluginRoot, process.cwd());
          assert.equal(options.expectedSessionId, "native-a");
        }
        if (headedRefused) throw new Error("selected headed client unavailable");
        return {
          ...native, send: async (value) => { headedSends.push(value); return "headed-message"; },
          close: () => { closed++; },
        };
      },
      createRemoteDriverSession: (native, options) => {
        assert.equal(driver, true);
        assert.equal(options.expectedSessionId, "native-a");
        assert.equal(options.ownerId, "synthetic-launch");
        return { ...native, send: async (value) => { driverSends.push(value); return "driver-message"; } };
      },
    },
    "./announce.mjs": { firstLoadThisSession: () => false },
    "./bridge-endpoint.mjs": {
      makeBridgeEndpoint: () => ({
        ep: endpointState, call,
        refresh: () => { endpointState.token = bridgeReady ? "synthetic-secret" : null; },
      }),
      resolveBridgeConfigDir: () => process.cwd(),
    },
    "./metadata.mjs": {
      processIdentity: () => ({ pid: 102, process_started_at: 1 }),
      resolveMachineAsync: async () => "synthetic",
      resolveMetadataAsync: async () => ({ machine: "synthetic", cwd: process.cwd() }),
      metadataRefresher: () => async () => false,
      refreshRegistrationMetadata: async (state) => state.meta,
    },
    "./machine-context.mjs": { machineLookup: () => async () => "synthetic" },
  };
  context.__dependencies = dependencies;
  // Stable VM scripts avoid the Node 22 experimental-module SIGSEGV. Only
  // the extension's explicit named imports are linked; its body is unchanged.
  const linked = (source + (composeDriver ? "\n" + driverSource : "")).replace(
    /export async function (activateBridgeExtension|activateDriverExtension)/g, "async function $1",
  ).replace(
    /^import\s+\{([^}]+)\}\s+from\s+["']([^"']+)["'];/gm,
    (_statement, names, name) => {
      const exports = dependencies[name];
      assert.ok(exports, `unexpected dependency ${name}`);
      for (const binding of names.split(",").map((part) => part.trim()).filter(Boolean)) {
        assert.match(binding, /^[A-Za-z_$][\w$]*$/);
        assert.ok(Object.hasOwn(exports, binding), `missing dependency export ${name}:${binding}`);
      }
      return `const {${names}} = __dependencies[${JSON.stringify(name)}];`;
    },
  );
  assert.doesNotMatch(linked, /^import\s/m, "unsupported extension import syntax");
  await new vm.Script(`(async () => {\n${linked}\nconst joinConnector = async () => (
    globalThis.joinedConnector = await activateBridgeExtension({
    joinSession: __dependencies["@microsoft/copilot-sdk/extension"].joinSession,
    pluginRoot: process.cwd(),
    nativeConnector: __nativeConnector,
    createDeliverySession: __createDeliverySession,
  }));
  ${composeDriver ? "await activateDriverExtension({ joinSession: joinConnector });" : "await joinConnector();"}
  \n})()`).runInContext(context);
  await settle();
  const poll = timers.find((timer) => timer.ms === 2_000);
  assert.ok(poll);
  if (autoPoll) {
    poll.fn();
    await settle();
  }
  const runDeferred = async () => {
    for (let count = 0; deferred.length; count++) {
      assert.ok(count < 10, "deferred inbox work must remain bounded");
      const task = deferred.shift();
      if (!task.cancelled) task.fn();
      await settle();
    }
  };
  return {
    calls, sends, logs, timers, handlers, poll, driverSends, headedSends, shutdowns, joined,
    nativeSession: session, joinedConnector: context.joinedConnector,
    joins, driverOptions, driverDescriptors, driverEvents, headedAdapter, headedUpdates,
    liveReads: () => liveReads,
    closed: () => closed, runDeferred, registeredSessions,
    publishBridge: () => { bridgeReady = true; },
    publishRetained: () => { compatibleReady = true; now += 60_000; },
    setHealthProbe: (mode) => { healthProbeMode = mode; now += 60_001; },
    advanceClock: (ms) => { now += ms; },
    runReplayProbeRetry: () => replayProbeRetry?.(),
    rename: (sid) => { session.sessionId = sid; nativeId = sid; },
  };
}

test("the selected retained inbox uses the executing connector, not installation provenance", async () => {
  const f = await load("1", 51, { liveConnector: true });
  assert.equal(f.sends.length, 1, JSON.stringify(f.logs));
  assert.ok(f.liveReads() > 0);
  assert.match(f.sends[0].prompt, /\nsynthetic message\n<\/agent-message>$/);
});

test("the selected retained inbox refuses a second live global Driver before input", async () => {
  const f = await load("1", 51, {
    liveConnector: true, liveExtensions: [{
      id: "plugin:agent-remote-driver:agent-remote-driver", name: "agent-remote-driver",
      source: "plugin", status: "running", pid: 103,
    }],
  });
  assert.equal(f.sends.length, 0);
  assert.ok(f.liveReads() > 0);
  f.poll.fn();
  await settle();
  assert.equal(f.sends.length, 0);
});

test("the composed headed inbox interrupts a running native turn before delivering its message", async () => {
  const messages = [];
  const effects = [];
  const f = await load("1", 51, {
    composeHeaded: true, autoPoll: false, retainedMessages: messages,
    send: () => { effects.push("send"); return "native-interrupt-message"; },
  });
  const event = (type, data = {}) => {
    for (const handler of [...f.handlers]) handler({ type, data });
  };
  try {
    await f.runDeferred();
    event("user.message", { content: "original seed" });
    event("assistant.turn_start");
    f.nativeSession.abort = async () => { effects.push("abort"); event("session.idle"); };
    messages.push({
      id: 1, body: "interrupting work", sender: "peer", kind: "prompt", delivery: "interrupt",
      handoff_id: "handoff-a", handoff_stage: "offered",
    });
    f.poll.fn();
    await settle();
    await settle();
    assert.deepEqual(effects, ["abort", "send"]);
    assert.equal(f.joins, 1);
    assert.equal(f.joinedConnector, f.nativeSession);
    assert.equal(f.sends.length, 1);
    assert.match(f.sends[0].prompt, /interrupting work/);
    assert.ok(f.calls.some((call) => call.body?.outcome === "sdk_accepted"));
    assert.equal(f.calls.some((call) => call.body?.outcome === "unknown"), false);
  } finally { f.headedAdapter.close(); }
});

test("a preceding composed Bridge input cannot start or complete a queued ACP prompt", async () => {
  const messages = [];
  const f = await load("1", 51, {
    composeHeaded: true, autoPoll: false, retainedMessages: messages,
  });
  const event = (type, data = {}) => {
    for (const handler of [...f.handlers]) handler({ type, data });
  };
  let prompt;
  try {
    await f.runDeferred();
    event("user.message", { content: "original seed" });
    event("session.idle");
    messages.push({
      id: 1, body: "preceding Bridge input", sender: "peer", kind: "prompt", delivery: "steer",
      handoff_id: "handoff-a", handoff_stage: "offered",
    });
    f.poll.fn();
    await settle();
    assert.equal(f.sends.length, 1);
    prompt = f.headedAdapter.handle({
      jsonrpc: "2.0", id: 1, method: "session/prompt",
      params: { sessionId: "native-a", prompt: [{ type: "text", text: "own ACP input" }] },
    });
    let completed = false;
    prompt.then(() => { completed = true; });
    await settle();
    assert.equal(f.sends.length, 2);
    event("user.message", { source: f.sends[0].source });
    event("assistant.message", { content: "predecessor output" });
    event("session.idle");
    await settle();
    assert.equal(completed, false, "ACP must wait for its own native input consumption");
    assert.equal(f.headedUpdates.length, 0, "predecessor output does not belong to this ACP prompt");
    event("user.message", { source: f.sends[1].source });
    event("assistant.message", { content: "own ACP answer" });
    event("session.idle");
    assert.equal((await prompt).result.stopReason, "end_turn");
    assert.deepEqual(f.headedUpdates.map((message) => message.params.update.content.text), [
      "own ACP answer",
    ]);
  } finally { f.headedAdapter.close(); await prompt; }
});

for (const selected of [undefined, "1"]) {
  test(`one joined native session composes Driver control with ${selected ? "retained" : "legacy"} Bridge delivery`, async () => {
    const f = await load(selected, 51, { autoPoll: false, composeDriver: true });
    assert.equal(f.joins, 1);
    assert.equal(f.joinedConnector, f.nativeSession);
    assert.equal(f.handlers.length, 2);
    assert.deepEqual(Array.from(f.joined.commands, (command) => command.name), ["peer"]);
    assert.equal(f.driverDescriptors.length, 1);
    assert.equal(f.driverDescriptors[0].controlProtocol, 2);
    await f.runDeferred();
    assert.equal(f.sends.length, 1);
    assert.equal(f.sends[0].source, "agent-bridge");
    const events = [];
    const unsubscribe = f.driverOptions.subscribe((event) => events.push(event));
    const event = { id: "shared-input", type: "user.message", data: { source: "user" } };
    for (const handler of f.handlers) handler(event);
    f.timers.find((timer) => timer.ms === 250).fn();
    assert.deepEqual(events, [event]);
    assert.deepEqual(f.driverEvents, [event]);
    await f.joined.commands[0].handler({});
    f.poll.fn();
    await settle();
    assert.equal(f.sends.length, 1, "peer mute applies without a second command registration");
    await f.driverOptions.send({
      content: "direct Driver input", mode: "enqueue", source: "agent-remote-driver-synthetic",
    });
    assert.equal(f.sends.length, 2);
    assert.deepEqual(f.sends[1], {
      prompt: "direct Driver input", mode: "enqueue", source: "agent-remote-driver-synthetic",
    });
    unsubscribe();
  });
}

test("a failed composed join preserves its error without publishing a Driver or retrying", async () => {
  const failure = new Error("selected native join refused");
  const effects = [];
  await assert.rejects(load("1", 51, {
    composeDriver: true, joinFailure: failure, activationEffects: effects,
  }), (error) => error === failure);
  assert.deepEqual(effects, ["ensure", "sweep", "join"]);
});

for (const selected of [undefined, "1"]) {
  test(`${selected ? "retained" : "legacy"} registration drains the actual joined session without a poll tick`, async () => {
    const f = await load(selected, 51, { autoPoll: false, initialSessionId: "stale-placeholder" });
    await f.runDeferred();
    assert.equal(f.sends.length, 1);
    assert.equal(f.sends[0].mode, "enqueue");
    const registrations = f.calls.filter((call) => call.route === "/api/v1/live-sessions");
    assert.deepEqual(registrations.map((call) => call.body.session_id), ["native-a"]);
  });
}

for (const resumed of [false, true]) {
  test(`idle drains fresh input ${resumed ? "after resume/re-registration" : "on the current registration"} without retrying an uncertain effect`, async () => {
    const messages = [];
    let active = true;
    const f = await load(undefined, 51, {
      autoPoll: false, inboxMessages: messages,
      send: () => {
        if (active) throw new Error("SDK unavailable during the active turn");
        return "accepted-idle-input";
      },
    });
    await f.runDeferred();
    f.handlers[0]({ type: "assistant.turn_start", data: {} });
    messages.push({
      id: 17, sender: "peer", body: "pending work", delivery: "steer",
      exact_session: true, original_session_id: "native-a",
    });
    f.poll.fn();
    await settle();
    assert.equal(f.sends[0].mode, "immediate");
    const notice = f.joined.hooks.onPostToolUse(
      { sessionId: "native-a" }, { sessionId: "native-a" },
    );
    assert.match(notice.additionalContext, /pending.*SDK submission/s);
    assert.doesNotMatch(notice.additionalContext, /END YOUR TURN/);
    active = false;
    if (resumed) {
      f.rename("resumed-session");
    }
    messages.push({
      id: 18, sender: "peer", body: "fresh idle work", delivery: "steer",
      exact_session: true, original_session_id: resumed ? "resumed-session" : "native-a",
    });
    f.handlers[0]({ type: "session.idle", data: {} });
    await f.runDeferred();
    assert.ok(messages.some((message) => message.id === 17), "uncertain input must remain retained");
    assert.equal(f.sends.length, 2);
    assert.equal(f.sends[1].mode, "enqueue");
    assert.match(f.sends[1].prompt, /msg-id="18"/);
    assert.equal(f.calls.some((call) => call.body?.outcome === "consumed"), false);
    if (resumed) assert.ok(f.calls.some((call) =>
      call.route === "/api/v1/live-sessions" && call.body.session_id === "resumed-session"));
  });
}

test("retained resume follows the SDK session getter when idle events omit sessionId", async () => {
  const f = await load("1", 51, { autoPoll: false });
  await f.runDeferred();
  assert.equal(f.sends.length, 1);
  f.rename("resumed-session");
  f.handlers[0]({ type: "assistant.idle", data: {} });
  await f.runDeferred();
  assert.equal(f.sends.length, 2);
  assert.match(f.sends[0].prompt, /retained-session="native-a"/);
  assert.match(f.sends[1].prompt, /retained-session="resumed-session"/);
  assert.ok(f.calls.some((call) =>
    call.route === "/api/v1/live-sessions/resumed-session/retained-inbox/begin"));
  assert.equal(f.calls.some((call) => call.body?.outcome === "consumed"), false);
});

test("heartbeat re-registration rearms idle inbox delivery after the Bridge loses its row", async () => {
  const messages = [];
  const f = await load(undefined, 51, { autoPoll: false, inboxMessages: messages });
  await f.runDeferred();
  assert.equal(f.registeredSessions.has("native-a"), true);
  f.registeredSessions.clear();
  messages.push({ id: 21, sender: "peer", body: "pending after restart", delivery: "steer" });
  f.timers.find((timer) => timer.ms === 30_000).fn();
  await settle();
  assert.equal(f.registeredSessions.has("native-a"), true);
  await f.runDeferred();
  await consumeLegacy(f);
  assert.equal(messages.length, 0);
  assert.equal(f.sends.length, 1);
  assert.equal(f.sends[0].mode, "enqueue");
  assert.match(f.sends[0].prompt, /msg-id="21"/);
});

test("idle resume re-registers the SDK identity even without any subsequent session event", async () => {
  const messages = [];
  const f = await load(undefined, 51, { autoPoll: false, initialSessionId: null, inboxMessages: messages });
  await f.runDeferred();
  assert.equal(f.registeredSessions.has("native-a"), true);
  f.rename("resumed-without-events");
  messages.push({
    id: 25, sender: "peer", body: "pending resume", delivery: "steer",
    exact_session: true, original_session_id: "resumed-without-events",
  });
  f.timers.find((timer) => timer.ms === 30_000).fn();
  await settle();
  await f.runDeferred();
  await consumeLegacy(f);
  assert.equal(f.registeredSessions.has("resumed-without-events"), true);
  assert.equal(messages.length, 0);
  assert.equal(f.sends.length, 1);
  assert.match(f.sends[0].prompt, /msg-id="25"/);
  assert.equal(f.sends[0].mode, "enqueue");
});

for (const selected of [undefined, "1"]) {
  test(`${selected ? "retained" : "legacy"} receiver loaded before Bridge auth recovers without a reload or new turn`, async () => {
    const f = await load(selected, 51, { autoPoll: false, tokenInitiallyMissing: true });
    await f.runDeferred();
    assert.equal(f.registeredSessions.size, 0);
    assert.equal(f.sends.length, 0);
    f.publishBridge();
    f.timers.find((timer) => timer.ms === 30_000).fn();
    await settle();
    await f.runDeferred();
    assert.equal(f.registeredSessions.has("native-a"), true);
    assert.equal(f.sends.length, 1);
    assert.equal(f.sends[0].mode, "enqueue");
  });
}

test("idle wakes coalesce, ignore sub-agents and preserve inbox order across idle arrivals", async () => {
  const messages = [];
  const f = await load(undefined, 51, { autoPoll: false, inboxMessages: messages });
  await f.runDeferred();
  f.handlers[0]({ type: "assistant.turn_start", data: {} });
  messages.push(...[31, 32].map((id) => ({
    id, sender: "peer", body: `pending ${id}`, delivery: "steer",
  })));
  const before = f.calls.length;
  f.handlers[0]({ type: "session.idle", agentId: "child", data: {} });
  await f.runDeferred();
  assert.equal(f.calls.length, before);
  f.handlers[0]({ type: "assistant.idle", data: {} });
  f.handlers[0]({ type: "session.idle", data: {} });
  await f.runDeferred();
  assert.equal(f.calls.slice(before).filter((call) => call.route.includes("/messages?")).length, 1);
  assert.deepEqual(f.sends.map((options) => options.prompt.match(/msg-id="(\d+)"/)[1]), ["31", "32"]);
  assert.ok(f.sends.every((options) => options.mode === "enqueue"));
  messages.push({ id: 33, sender: "peer", body: "arrived while idle", delivery: "queue" });
  f.poll.fn();
  await settle();
  assert.equal(f.sends.length, 3);
  assert.match(f.sends[2].prompt, /msg-id="33"/);
  f.poll.fn();
  await settle();
  assert.equal(f.sends.length, 3);
});

test("shutdown cancels an admitted deferred inbox wake without replacing the session", async () => {
  const f = await load(undefined, 51, { autoPoll: false });
  f.shutdowns.get("SIGTERM")();
  await f.runDeferred();
  assert.equal(f.sends.length, 0);
  assert.equal(f.closed(), 0);
});

test("actual retained activation reconstructs represented transcript without sending a prompt", async () => {
  const f = await load("1", 50, { historyReplay: true });
  assert.equal(f.sends.length, 0);
  const replay = f.calls.find((call) => call.route.endsWith("/events?replay=true"));
  assert.ok(replay, f.logs.join("\n"));
  assert.equal(replay.body.events.length, 1);
  assert.equal(replay.body.events[0].id, "history-one");
  assert.equal(replay.body.events[0].timestamp, 1767225600.125);
  assert.equal(replay.body.replay_complete, true);
  const registration = f.calls.find((call) => call.route === "/api/v1/live-sessions").body;
  assert.equal(registration.qualified_events, true);
  assert.equal(replay.body.producer.pid, registration.pid);
  assert.equal(replay.body.producer.process_started_at, registration.process_started_at);
  assert.ok(f.calls.some((call) => call.route.endsWith("/disposition") && call.body.state === "completed"));
  assert.equal(f.calls.some((call) => call.route.endsWith("/begin")), false);
});

for (const [reason, options, count] of [
  ["byte window", { historySkippedBytes: delivery.REPLAY_MAX_BYTES }, 1],
  ["event window", {
    historyText: Array.from({ length: delivery.REPLAY_MAX_EVENTS + 1 }, (_, i) =>
      JSON.stringify({ id: `turn-${i}`, type: "assistant.turn_start" })).join("\n"),
  }, delivery.REPLAY_MAX_EVENTS],
  ["torn JSON line", { historyText: '{"type":"assistant.turn_end","id":"kept"}\n{"type":' }, 1],
  ["short read", { historyShortRead: true }, 1],
]) {
  test(`actual retained replay declares incomplete ${reason}`, async () => {
    const f = await load("1", 50, { historyReplay: true, ...options });
    const replay = f.calls.find((call) => call.route.endsWith("/events?replay=true"));
    assert.ok(replay, f.logs.join("\n"));
    assert.equal(replay.body.replay_complete, false);
    assert.equal(replay.body.events.length, count);
  });
}

test("the real flusher sends the registration's producer and only SDK event times", async () => {
  const f = await load(undefined, 50);
  const registration = f.calls.find((call) => call.route === "/api/v1/live-sessions").body;
  f.handlers[0]({
    id: "timestamped", type: "assistant.turn_start", timestamp: "2026-01-01T01:00:00.125+01:00",
    sessionId: f.nativeSession.sessionId,
  });
  f.handlers[0]({
    id: "no-timezone", type: "assistant.turn_end", timestamp: "2026-01-01T01:00:00",
    sessionId: f.nativeSession.sessionId,
  });
  f.timers.find((timer) => timer.ms === 1_000).fn();
  await settle();
  const events = f.calls.find((call) => call.route.endsWith("/events")).body;
  assert.equal(events.producer.pid, registration.pid);
  assert.equal(events.producer.process_started_at, registration.process_started_at);
  assert.equal(events.events[0].timestamp, 1767225600.125);
  assert.equal("timestamp" in events.events[1], false);
});

for (const capability of [false, 2, "1"]) {
  test(`flush and replay use the legacy wire without the exact producer capability: ${typeof capability} ${capability}`, async () => {
    const f = await load("1", 50, { historyReplay: true, fencedEvents: capability });
    const registration = f.calls.find((call) => call.route === "/api/v1/live-sessions");
    assert.equal("qualified_events" in registration.body, false);
    assert.equal(registration.body.pid, 102);
    assert.equal(registration.body.process_started_at, 1);
    const replay = f.calls.find((call) => call.route.endsWith("/events?replay=true"));
    assert.deepEqual(Object.keys(replay.body), ["events"]);
    assert.equal(replay.body.events[0].id, "history-one");
    f.handlers[0]({
      id: "legacy-live", type: "assistant.turn_start", sessionId: f.nativeSession.sessionId,
      timestamp: "2026-01-01T00:00:00.125Z",
    });
    f.timers.find((timer) => timer.ms === 1_000).fn();
    await settle();
    const flush = f.calls.find((call) => call.route.endsWith("/events"));
    assert.deepEqual(Object.keys(flush.body), ["events"]);
    assert.equal(flush.body.events[0].id, "legacy-live");
  });
}

for (const mode of ["fail", "move"]) {
  test(`ordinary SDK events survive a health probe that ${mode}s before any POST`, async () => {
    const f = await load(undefined, 50);
    const flush = f.timers.find((timer) => timer.ms === 1_000);
    f.setHealthProbe(mode);
    f.handlers[0]({
      id: "queued-before-health", type: "assistant.turn_start", sessionId: f.nativeSession.sessionId,
      timestamp: "2026-01-01T00:00:00.125Z",
    });
    flush.fn();
    await settle();
    assert.equal(f.calls.filter((call) => call.route.endsWith("/events")).length, 0);
    f.setHealthProbe(null);
    flush.fn();
    await settle();
    const posts = f.calls.filter((call) => call.route.endsWith("/events"));
    assert.equal(posts.length, 1);
    assert.equal(posts[0].body.events[0].id, "queued-before-health");
    assert.equal(posts[0].body.producer.pid, 102);
    if (mode === "move") {
      assert.equal(posts[0].base, "http://127.0.0.1:9281");
      assert.ok(f.calls.slice(0, f.calls.indexOf(posts[0])).some((call) =>
        call.route === "/api/v1/live-sessions" && call.base === posts[0].base && call.body.qualified_events));
    }
  });
}

test("failed health results back off sequential flush attempts without discarding queued work", async () => {
  const f = await load(undefined, 50);
  const flush = f.timers.find((timer) => timer.ms === 1_000);
  f.setHealthProbe("fail");
  f.handlers[0]({
    id: "queued-backoff", type: "assistant.turn_start", sessionId: f.nativeSession.sessionId,
    timestamp: "2026-01-01T00:00:00.125Z",
  });
  const before = f.calls.filter((call) => call.route === "/health").length;
  flush.fn();
  await settle();
  f.advanceClock(1_000);
  flush.fn();
  await settle();
  assert.equal(f.calls.filter((call) => call.route === "/health").length, before + 1);
  assert.equal(f.calls.filter((call) => call.route.endsWith("/events")).length, 0);
  f.setHealthProbe(null);
  flush.fn();
  await settle();
  assert.equal(f.calls.filter((call) => call.route.endsWith("/events"))[0].body.events[0].id, "queued-backoff");
});

for (const loss of ["failed POST", "queue overflow"]) {
  test(`the qualified flusher reports a sticky tool history gap after ${loss}`, async () => {
    const f = await load(undefined, 50, { eventFailure: loss === "failed POST" ? "throw" : undefined });
    const flush = f.timers.find((timer) => timer.ms === 1_000);
    const emit = (id, type, data) => f.handlers[0]({
      id, type, data, sessionId: f.nativeSession.sessionId, timestamp: "2026-01-01T00:00:00Z",
    });
    emit("dropped-root-tool", "tool.execution_start", { toolCallId: "fixture" });
    if (loss === "failed POST") {
      flush.fn();
      await settle();
      flush.fn(); // Report the gap even if no ordinary events are waiting.
      await settle();
      const gap = f.calls.filter((call) => call.route.endsWith("/events")).at(-1).body;
      assert.equal(gap.events.length, 0);
      assert.equal(gap.history_gap, true);
    } else {
      for (let i = 0; i < 1_000; i++) emit(`message-${i}`, "assistant.message", { content: "fixture" });
      flush.fn();
      await settle();
    }
    emit("later-idle", "assistant.idle", {});
    flush.fn();
    await settle();
    const posts = f.calls.filter((call) => call.route.endsWith("/events"));
    assert.equal(posts.at(-1).body.history_gap, true);
    assert.equal(posts.flatMap(({ body }) => body.events).filter(({ id }) => id === "dropped-root-tool").length,
      loss === "failed POST" ? 1 : 0);
  });
}

test("accepted empty or deduplicated replay still completes with zero ingested events", async () => {
  const f = await load("1", 50, {
    historyReplay: true, historyResponse: { replay_accepted: true, ingested: 0 },
  });
  assert.equal(f.sends.length, 0);
  assert.ok(f.calls.some((call) => call.route.endsWith("/disposition") && call.body.state === "completed"));
});

test("a failed replay health probe recovers before the original control is settled", async () => {
  const f = await load("1", 50, { historyReplay: true, historyProbeFailure: true });
  assert.equal(f.calls.filter((call) => call.route.endsWith("/events?replay=true")).length, 0);
  f.runReplayProbeRetry();
  await settle();
  const posts = f.calls.filter((call) => call.route.endsWith("/events?replay=true"));
  assert.equal(posts.length, 1);
  assert.equal(posts[0].body.producer.pid, 102);
  assert.ok(f.calls.some((call) => call.route.endsWith("/disposition") && call.body.state === "completed"));
});

for (const [label, historyResponse] of [
  ["expired", { replay_accepted: false, ingested: 0 }],
  ["missing acceptance", { ingested: 0 }],
  ["malformed acceptance", { replay_accepted: "true", ingested: 1 }],
  ["different context", { session_id: "another-session", replay_accepted: true, ingested: 1 }],
]) {
  test(`HTTP success for ${label} history never falsely completes the retained control`, async () => {
    const f = await load("1", 50, { historyReplay: true, historyResponse });
    assert.ok(f.calls.some((call) => call.route.endsWith("/events?replay=true")));
    assert.equal(f.sends.length, 0);
    assert.equal(f.calls.some((call) => call.route.endsWith("/disposition") && call.body.state === "completed"), false);
    assert.ok(f.calls.some((call) => call.route.endsWith("/disposition") && call.body.state === "unknown"));
    f.poll.fn();
    await settle();
    assert.equal(f.calls.filter((call) => call.route.endsWith("/events?replay=true")).length, 1);
  });
}

test("a provider without the native retained capability keeps legacy compatibility", async () => {
  const f = await load(undefined);
  assert.equal(f.sends.length, 1);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  await consumeLegacy(f);
  assert.ok(f.calls.some((call) => call.route.endsWith("/messages/ack")));
  assert.ok(f.calls.some((call) => call.route.endsWith("/controls")));
  assert.equal(f.calls.some((call) => call.route.includes("/retained-inbox")), false);
});

test("a capable provider selects durable handoff by default without a legacy ACK", async () => {
  const f = await load(undefined, 52, { compatible: true });
  assert.equal(f.sends.length, 1);
  const begin = f.calls.findIndex((call) => call.route.endsWith("/begin"));
  const accepted = f.calls.findIndex((call) => call.body?.outcome === "sdk_accepted");
  assert.ok(begin >= 0 && accepted > begin);
  assert.match(f.sends[0].prompt, /retained-session="native-a"/);
  assert.equal(f.calls.some((call) => call.route.includes("/messages?")), false);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  assert.equal(f.calls.some((call) => call.body?.outcome === "consumed"), false);
});

test("retained cutover settles legacy ACKs before delayed event flushing", async () => {
  let acknowledge = false;
  const messages = [{ id: 1, body: "legacy body", kind: "prompt", delivery: "steer" }];
  const f = await load(undefined, 52, {
    compatible: false, inboxMessages: messages, legacyAck: () => acknowledge,
  });
  assert.equal(f.sends.length, 1);
  f.publishRetained();
  const before = f.calls.filter((call) => call.route.includes("/messages?")).length;
  f.poll.fn();
  await settle();
  assert.ok(f.calls.filter((call) => call.route.includes("/messages?")).length > before);
  f.handlers[0]({
    id: "native-input", type: "user.message", sessionId: "native-a",
    data: { source: "agent-bridge", content: f.sends[0].prompt },
  });
  f.poll.fn();
  await settle();
  assert.ok(f.calls.some((call) => call.route.endsWith("/messages/ack")));
  assert.equal(f.calls.some((call) => call.route.includes("/retained-inbox")), false);
  assert.equal(f.calls.some((call) => call.route.endsWith("/events")), false);
  acknowledge = true;
  f.poll.fn();
  await settle();
  assert.equal(messages.length, 0);
  f.poll.fn();
  await settle();
  assert.ok(f.calls.some((call) => call.route.endsWith("/negotiate")));
  f.timers.find((timer) => timer.ms === 1_000).fn();
  await settle();
  f.poll.fn();
  await settle();
  assert.equal(f.sends.length, 1);
});

test("retained selection cannot overtake an awaited legacy inbox read", async () => {
  const messages = [];
  let hold = false, release;
  const waiting = new Promise((resolve) => { release = resolve; });
  const f = await load(undefined, 52, {
    compatible: false, inboxMessages: messages,
    legacyPoll: (result) => hold ? waiting.then(() => result) : result,
  });
  messages.push({ id: 1, body: "legacy body", kind: "prompt", delivery: "steer" });
  hold = true;
  f.poll.fn();
  await settle();
  f.publishRetained();
  f.poll.fn();
  await settle();
  assert.equal(f.calls.some((call) => call.route.includes("/retained-inbox")), false);
  release();
  await settle();
  await f.runDeferred();
  assert.equal(f.sends.length, 1);
  assert.doesNotMatch(f.sends[0].prompt, /retained-handoff=/);
});

test("retained selection waits for an in-flight legacy mode RPC", async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const modes = [];
  const f = await load(undefined, 52, {
    compatible: false, inboxMessages: [],
    legacyControls: [{ id: 10, kind: "control:set-mode", body: "autopilot" }],
    modeSet: async ({ mode }) => {
      modes.push(mode);
      await pending;
      return { modeApplied: true };
    },
  });
  assert.deepEqual(modes, ["autopilot"]);
  try {
    f.publishRetained();
    f.poll.fn();
    await settle();
    assert.equal(f.calls.some((call) => call.route.includes("/retained-inbox")), false);
  } finally {
    release();
    await settle();
  }
  f.poll.fn();
  await settle();
  const acknowledged = f.calls.findIndex((call) => call.route.endsWith("/controls/ack"));
  const negotiated = f.calls.findIndex((call) => call.route.endsWith("/negotiate"));
  assert.ok(acknowledged >= 0 && negotiated > acknowledged);
});

test("capable default selection retains an ambiguous SDK effect instead of legacy redelivery", async () => {
  const receipts = [];
  const f = await load(undefined, 52, {
    compatible: true, retainedReceipts: receipts,
    send: () => { throw new Error("SDK effect may have happened"); },
  });
  assert.equal(f.sends.length, 1);
  assert.ok(f.calls.some((call) => call.body?.outcome === "unknown"));
  const enrollment = f.calls.find((call) => call.route.endsWith("/enroll")).body.consumer;
  receipts.push({
    session_id: "native-a", message_id: 1, handoff_id: "handoff-a",
    consumer: enrollment, stage: "unknown", admitted_at: 1,
    handoff_started_at: 2, sdk_accepted_at: null, consumed_at: null,
  });
  f.poll.fn();
  await settle();
  assert.equal(f.sends.length, 1);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  assert.equal(f.calls.some((call) => call.body?.outcome === "consumed"), false);
});

test("actual extension observes exact native metadata before SDK send", async () => {
  const current = await load(undefined, 51, { exact: true });
  assert.equal(current.sends.length, 1);
  await consumeLegacy(current);
  assert.ok(current.calls.some((call) => call.route.endsWith("/messages/ack")));
  const changed = await load(undefined, 51, { exact: true, nativeId: "successor" });
  assert.equal(changed.sends.length, 0);
  assert.equal(changed.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  assert.ok(changed.logs.some((line) => line.includes("native context changed")));
});

test("a pending exact-native lookup stalls inbox progress while liveness stays fresh", async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const f = await load(undefined, 51, { exact: true, snapshot: () => pending });
  const inboxCalls = () => f.calls.filter((call) => call.route.includes("/messages?")).length;
  const registrations = () => f.calls.filter((call) => call.route === "/api/v1/live-sessions").length;
  assert.equal(inboxCalls(), 1);
  assert.equal(f.sends.length, 0);
  const before = registrations();
  for (let tick = 0; tick < 3; tick++) {
    f.poll.fn();
    f.timers.find((timer) => timer.ms === 30_000).fn();
    await settle();
  }
  assert.ok(registrations() > before);
  assert.equal(inboxCalls(), 1);
  assert.equal(f.sends.length, 0);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  release({ sessionId: "native-a", workingDirectory: process.cwd() });
  await settle();
  assert.equal(f.sends.length, 1);
  await consumeLegacy(f);
  assert.ok(f.calls.some((call) => call.route.endsWith("/messages/ack")));
});

test("a pending SDK send holds the drain and ACK without blocking heartbeat", async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const f = await load(undefined, 51, { send: () => pending });
  assert.equal(f.sends.length, 1);
  const before = f.calls.length;
  f.poll.fn();
  f.timers.find((timer) => timer.ms === 30_000).fn();
  await settle();
  assert.equal(f.sends.length, 1);
  assert.equal(f.calls.filter((call) => call.route.includes("/messages?")).length, 1);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  assert.ok(f.calls.slice(before).some((call) => call.route === "/api/v1/live-sessions"));
  release("sdk-message-a");
  await settle();
  await consumeLegacy(f);
  assert.ok(f.calls.some((call) => call.route.endsWith("/messages/ack")));
});

test("SDK acceptance alone does not produce a represented model-input event", async () => {
  const f = await load(undefined);
  assert.equal(f.sends.length, 1);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  const flush = f.timers.find((timer) => timer.ms === 1_000);
  flush.fn();
  await settle();
  assert.equal(f.calls.some((call) => call.route.endsWith("/events")), false);
  assert.equal(f.handlers[0]({
    id: "input-a", type: "user.message", sessionId: "native-a",
    data: { source: "agent-bridge", content: f.sends[0].prompt },
  }), undefined);
  flush.fn();
  await settle();
  const events = f.calls.filter((call) => call.route.endsWith("/events"));
  assert.equal(events.length, 1);
  assert.equal(events[0].body.events[0].id, "input-a");
});

test("post-tool notification sees a stalled drain without network or false consumption", async () => {
  const f = await load(undefined, 51, { exact: true, snapshot: () => new Promise(() => {}) });
  const before = f.calls.length;
  const hook = f.joined.hooks.onPostToolUse;
  const input = { sessionId: "native-a", toolCallId: "tool-a" };
  const invocation = { sessionId: "native-a" };
  const notice = hook(input, invocation);
  assert.match(notice.additionalContext, /1 pending.*SDK submission/s);
  assert.doesNotMatch(notice.additionalContext, /END YOUR TURN/);
  assert.equal(hook(input, invocation), undefined);
  assert.equal(f.joined.hooks.onPostToolUseFailure(input, invocation), undefined);
  assert.equal(f.calls.length, before);
  assert.equal(f.sends.length, 0);
  assert.equal(f.calls.some((call) => call.route.endsWith("/messages/ack")), false);
  f.timers.find((timer) => timer.ms === 1_000).fn();
  await settle();
  const observation = f.calls.find((call) => call.route.endsWith("/events")).body.events[0];
  assert.equal(observation.type, "bridge.delivery_observation");
  assert.deepEqual(JSON.parse(JSON.stringify(observation.data)), {
    stage: "hook_notice", source: "pending-input-set-v1", session_id: "native-a",
    pending_count: 1, incomplete: false, delivery_path: "legacy",
  });
});

for (const selected of [undefined, "1"]) {
  test(`${selected ? "retained" : "legacy"} submission clears the yield notice without claiming consumption`, async () => {
    let release;
    const pending = new Promise((resolve) => { release = resolve; });
    const f = await load(selected, 51, { send: () => pending });
    const hook = f.joined.hooks.onPostToolUse;
    const input = { sessionId: "native-a" };
    const invocation = { sessionId: "native-a" };
    assert.equal(f.sends.length, 1);
    assert.equal(hook({ ...input, agentId: "child" }, invocation), undefined);
    assert.equal(hook({ ...input, parentToolCallId: "parent" }, invocation), undefined);
    assert.equal(hook({ ...input, sessionId: "child" }, invocation), undefined);
    assert.equal(hook(input, { sessionId: "foreign" }), undefined);
    if (selected) {
      assert.match(hook(input, invocation).additionalContext, /1 pending/);
      f.timers.find((timer) => timer.ms === 1_000).fn();
      await settle();
      const diagnostic = f.calls.find((call) => call.route.endsWith("/events")).body.events[0].data;
      const enrolled = f.calls.find((call) => call.route.endsWith("/enroll")).body.consumer;
      assert.equal(diagnostic.consumer_incarnation, enrolled.incarnation);
      assert.equal(diagnostic.delivery_path, "retained");
    }
    release("sdk-message-a");
    await settle();
    assert.equal(hook(input, invocation), undefined);
    f.timers.find((timer) => timer.ms === 1_000).fn();
    await settle();
    assert.equal(f.calls.some((call) => call.route.endsWith("/events")), Boolean(selected));
    assert.equal(f.calls.some((call) => call.body?.outcome === "consumed"), false);
    assert.equal(f.sends.length, 1);
  });
}

test("intentional mute suppresses pending-input hooks", async () => {
  const f = await load(undefined, 51, { muted: true });
  assert.equal(f.sends.length, 0);
  assert.equal(f.joined.hooks.onPostToolUse(
    { sessionId: "native-a" }, { sessionId: "native-a" },
  ), undefined);
});

test("held exact-session legacy message and recovered unknown retained receipt emit no post-tool notice", async () => {
  const input = { sessionId: "native-a" };
  const invocation = { sessionId: "native-a" };

  const legacy = await load(undefined, 51, {
    inboxMessages: [{
      id: 9, body: "exact body", sender: "peer", kind: "prompt", delivery: "steer",
      exact_session: true, original_session_id: "different-session",
    }],
  });
  assert.equal(legacy.sends.length, 0);
  assert.equal(legacy.joined.hooks.onPostToolUse(input, invocation), undefined);

  const retainedUnknown = await load("1", 51, {
    retainedReceipts: [{
      session_id: "native-a", message_id: 12, handoff_id: "handoff-12",
      consumer: { session_id: "native-a", incarnation: "prior-incarnation" },
      stage: "unknown", delivery: "queue",
      admitted_at: 1, handoff_started_at: 2, sdk_accepted_at: null, consumed_at: null,
    }],
  });
  assert.equal(retainedUnknown.sends.length, 0);
  assert.equal(retainedUnknown.joined.hooks.onPostToolUse(input, invocation), undefined);
});

for (const eventFailure of ["http", "throw"]) {
  test(`root-input receipt survives a failed event POST (${eventFailure}) without another send`, async () => {
    const f = await load(undefined, 51, { eventFailure });
    f.handlers[0]({
      id: "input-a", type: "user.message", sessionId: "native-a",
      data: { source: "agent-bridge", content: f.sends[0].prompt },
    });
    f.handlers[0]({
      id: "output-a", type: "assistant.message", sessionId: "native-a", data: { content: "output" },
    });
    const flush = f.timers.find((timer) => timer.ms === 1_000);
    flush.fn();
    await settle();
    flush.fn();
    await settle();
    const posts = f.calls.filter((call) => call.route.endsWith("/events"));
    assert.equal(posts.length, 2);
    assert.deepEqual(Array.from(posts[0].body.events, (event) => event.id), ["input-a", "output-a"]);
    assert.deepEqual(Array.from(posts[1].body.events, (event) => event.id), ["input-a"]);
    assert.equal(f.sends.length, 1);
    flush.fn();
    await settle();
    assert.equal(f.calls.filter((call) => call.route.endsWith("/events")).length, 2);
  });
}

test("ordinary event bursts cannot evict buffered root-input evidence", async () => {
  const f = await load(undefined);
  f.handlers[0]({
    id: "input-a", type: "user.message", sessionId: "native-a",
    data: { source: "agent-bridge", content: f.sends[0].prompt },
  });
  for (let id = 0; id < 1_010; id++) {
    f.handlers[0]({
      id: `output-${id}`, type: "assistant.message", sessionId: "native-a", data: {},
    });
  }
  f.timers.find((timer) => timer.ms === 1_000).fn();
  await settle();
  const post = f.calls.find((call) => call.route.endsWith("/events"));
  assert.equal(post.body.events.length, 250);
  assert.equal(post.body.events[0].id, "input-a");
});

test("an unconfirmed receipt retains its original native session across a binding change", async () => {
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const f = await load(undefined, 51, { eventFailure: () => pending });
  f.handlers[0]({
    id: "input-a", type: "user.message", sessionId: "native-a",
    data: { source: "agent-bridge", content: f.sends[0].prompt },
  });
  const flush = f.timers.find((timer) => timer.ms === 1_000);
  flush.fn();
  await settle();
  f.rename("successor");
  f.handlers[0]({
    id: "successor-output", type: "assistant.message", sessionId: "successor", data: {},
  });
  await f.runDeferred();
  release({ ok: false, status: 503 });
  await settle();
  flush.fn();
  await settle();
  const posts = f.calls.filter((call) => call.route.endsWith("/events"));
  assert.equal(posts[0].route, "/api/v1/live-sessions/native-a/events");
  assert.equal(posts[1].route, "/api/v1/live-sessions/successor/events");
  assert.deepEqual(Array.from(posts[1].body.events, (event) => event.id), ["successor-output"]);
  flush.fn();
  await settle();
  const retry = f.calls.filter((call) => call.route.endsWith("/events"))[2];
  assert.equal(retry.route, "/api/v1/live-sessions/native-a/events");
  assert.deepEqual(Array.from(retry.body.events, (event) => event.id), ["input-a"]);
  assert.equal(f.sends.length, 1);
});

test("actual selected extension exclusively wires retained delivery off the event handler", async () => {
  const f = await load("1");
  assert.equal(f.sends.length, 1);
  assert.match(f.sends[0].prompt, /retained-handoff="handoff-a"/);
  assert.ok(f.calls.some((call) => call.route.endsWith("/begin")));
  assert.equal(f.calls.some((call) => /\/messages|\/controls/.test(call.route)), false);
  const count = f.calls.length;
  assert.equal(f.handlers[0]({
    type: "user.message", sessionId: "native-a", data: { source: "agent-bridge" },
  }), undefined);
  assert.equal(f.calls.length, count);
});

test("actual selected extension holds on old protocol instead of silently downgrading", async () => {
  const f = await load("1", 49);
  assert.equal(f.sends.length, 0);
  assert.equal(f.calls.some((call) => /\/messages|\/controls|\/enroll/.test(call.route)), false);
  assert.ok(f.logs.some((line) => line.includes("protocol 50")));
});

test("launch-selected receiving uses the public SDK without invoking private driver authority", async () => {
  const f = await load("0", 50, { driver: true });
  assert.equal(f.sends.length, 1);
  assert.equal(f.driverSends.length, 0);
  assert.equal(f.calls.some((call) => /\/messages|\/controls/.test(call.route)), false);
  const old = await load("0", 49, { driver: true });
  assert.equal(old.sends.length, 0);
  assert.equal(old.driverSends.length, 0);
  assert.equal(old.calls.some((call) => /\/messages|\/controls|\/enroll/.test(call.route)), false);
});

for (const selected of [undefined, "1"]) {
test(`${selected ? "explicit" : "default"} retained adapter reconciles native consumption without usable SDK history`, async () => {
  const receipts = [];
  const f = await load(selected, 52, { compatible: true, retainedReceipts: receipts });
  assert.equal(f.sends.length, 1);
  const enrollment = f.calls.find((call) => call.route.endsWith("/enroll")).body.consumer;
  receipts.push({
    session_id: "native-a", message_id: 1, handoff_id: "handoff-a",
    consumer: structuredClone(enrollment), stage: "sdk_accepted",
    admitted_at: 1, handoff_started_at: 2, sdk_accepted_at: 3, consumed_at: null,
  });
  f.nativeSession.getEvents = async () => { throw new Error("native history unavailable"); };
  f.poll.fn();
  await settle();
  const before = f.calls.length;
  for (const handler of f.handlers) handler({
    id: "original-native-input", type: "user.message",
    data: { source: "agent-bridge", content: "timeline display", turnId: "consuming-native-turn",
      transformedContent: f.sends[0].prompt },
  });
  assert.equal(f.calls.length, before, "the native event callback must perform no I/O");
  f.poll.fn();
  await settle();
  assert.equal(receipts[0].stage, "consumed");
  assert.equal(f.calls.filter((call) => call.body?.outcome === "consumed").length, 1);
  assert.equal(f.sends.length, 1);
  f.shutdowns.get("SIGTERM")();
});
}

test("headed receiving preserves one-shot receipts using the public native SDK", async () => {
  for (const driver of [false, true]) {
    const f = await load("0", 50, { headed: true, driver });
    assert.equal(f.sends.length, 1);
    assert.equal(f.driverSends.length, 0);
    assert.equal(f.headedSends.length, 0);
    assert.match(f.sends[0].prompt, /retained-handoff="handoff-a"/);
    assert.equal(f.sends[0].mode, "enqueue");
    assert.ok(f.calls.filter((call) => /\/negotiate|\/enroll|\/begin|\/outcome/.test(call.route))
      .every((call) => call.body.receiving_api === "native-sdk-v1"));
    assert.equal(f.calls.some((call) => /\/messages|\/controls/.test(call.route)), false);
    f.shutdowns.get("SIGTERM")();
    assert.equal(f.closed(), 0);
  }
});

test("revoked or missing private headed control cannot gate ordinary native delivery", async () => {
  const f = await load("0", 50, { headed: true, headedRefused: true });
  assert.equal(f.sends.length, 1);
  assert.equal(f.headedSends.length, 0);
  const old = await load("0", 49, { headed: true });
  assert.equal(old.sends.length, 0);
  assert.equal(old.driverSends.length, 0);
  assert.equal(old.headedSends.length, 0);
  assert.equal(old.calls.some((call) => /\/messages|\/controls|\/enroll/.test(call.route)), false);
});

test("new native receiving refuses an old provider before enrollment or begin", async () => {
  const f = await load("1", 52, { compatible: false, headed: true });
  assert.equal(f.sends.length, 0);
  assert.equal(f.calls.some((call) => /\/negotiate|\/enroll|\/begin/.test(call.route)), false);
  assert.ok(f.logs.some((line) => line.includes("compatible native inbox support required")));
});
