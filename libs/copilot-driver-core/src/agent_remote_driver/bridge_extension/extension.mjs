// agent-bridge live-session registration extension
//
// Owned by Copilot Driver Core; the agent-bridge SDK adapter activates it in every
// *interactive* Copilot CLI session (extensions do NOT load in ACP-mode
// sessions -- those are bridge-owned and tracked natively). This extension
// makes an interactive CLI session a first-class citizen of the fabric by
// registering it with the local agent-bridge, so the bridge can later
// represent and message it. Phase 1: registration + heartbeat only.
//
// HOT-POTATO DISCIPLINE (load-bearing): a session.on(...) handler runs on the
// CLI's own event loop. It must NEVER block or await slow work (network I/O,
// session.send). Handlers here do only fast, synchronous, in-memory
// bookkeeping and return immediately; all bridge I/O happens off the event
// loop -- on a decoupled heartbeat timer, fire-and-forget with .catch(). This
// is the same shape the context-handoff extension uses (observe on the
// handler, act on the idle/timer boundary).
//
// BEST-EFFORT: if the local bridge is absent (e.g. a machine without
// agent-bridge) or unreachable, the extension degrades silently -- the CLI
// session runs exactly as before; it simply is not represented. It never
// throws into the CLI.

import { existsSync, readFileSync } from "node:fs";
import { open } from "node:fs/promises";
import { isAbsolute, join } from "node:path";
import { homedir } from "node:os";
import {
  InFlightMessages, MainTurn, PendingInputNotice, REPLAY_MAX_BYTES, adoptSessionId, consumedMessageId,
  drainControls, drainInbox, isSubAgentEvent, representedEvent, serializedRegister,
  representedTranscript,
} from "./delivery.mjs";
import { firstLoadThisSession } from "./announce.mjs";
import { makeBridgeEndpoint, resolveBridgeConfigDir } from "./bridge-endpoint.mjs";
import {
  metadataRefresher, processIdentity, refreshRegistrationMetadata, resolveMachineAsync, resolveMetadataAsync,
} from "./metadata.mjs";
import { machineLookup } from "./machine-context.mjs";
import { createRetainedInbox, retainedDeliverySelected } from "./retained-delivery.mjs";
import { isRemoteDriverSource, selectedLoadout } from "./remote-driver.mjs";
import { PendingQuestions, QUESTION_TYPES, pollQuestions } from "./questions.mjs";
import { DeliveryAttention, publishDeliveryAttention } from "./delivery-state.mjs";

export async function activateBridgeExtension({
  joinSession, pluginRoot, nativeConnector, createDeliverySession = (native) => native,
}) {
  // Bridge-owned headless ACP children are tracked natively by Session Host
  // and must not self-register into live_sessions when the CLI loads extensions.
  if (
    /^(1|true|yes|on)$/i.test(process.env.AGENT_BRIDGE_ACP_SESSION || "")
    && process.env.COPILOT_DRIVER_HEADED_CLIENT === undefined
    && !process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT
  ) {
    return;
  }
  // --- Constants ---
  const HEARTBEAT_MS = 30_000; // refresh liveness (updated_at) every 30s
  const HTTP_TIMEOUT_MS = 4_000; // bridge is local; keep it snappy
  const FLUSH_MS = 1_000; // periodic backstop drain for represented events
  const FAST_FLUSH_MS = 25; // coalesced micro-flush for turn/lifecycle/control transitions
  const MAX_QUEUE = 1_000; // prioritize root-input evidence; report all-receipt overflow
  const SEEN_EVENT_CAP = 4_096; // bounded set of recent event ids for redelivery dedup
  const FLUSH_BATCH = 250; // max events POSTed per flush
  const INBOX_POLL_MS = 2_000; // poll the bridge for messages to deliver every 2s
  // Delivery (Phase 2 write path) is SEAMLESS by default. This is a
  // single-operator, multi-agent mesh: the operator owns every agent and the
  // transport (localhost bind + operator-secured SSH + local bearer token), so a
  // message reaching the session that should have it needs no per-session opt-in.
  // `/peer` is an optional MUTE (not a gate); AGENT_BRIDGE_DELIVERY=0 (or
  // off/false/no) starts a session muted.
  const DELIVERY_DEFAULT_ON = !/^(0|false|off|no)$/i.test(
    process.env.AGENT_BRIDGE_DELIVERY || "",
  );
  // Explicit Driver consumers require retained delivery even before discovery.
  // Ordinary sessions select it from the provider's advertised native contract.
  const HEADED_CLIENT = process.env.COPILOT_DRIVER_HEADED_CLIENT;
  delete process.env.COPILOT_DRIVER_HEADED_CLIENT;
  let RETAINED_INBOX = retainedDeliverySelected(process.env.AGENT_BRIDGE_RETAINED_INBOX)
    || Boolean(process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT) || HEADED_CLIENT !== undefined;
  // SDK event types we represent (Phase 5). Everything else is intentionally not
  // forwarded -- the bridge-side translator maps exactly this subset into its
  // event vocabulary; keeping the whitelist here avoids buffering noise.
  const REPRESENT_TYPES = new Set([
    "user.message",
    "assistant.turn_start",
    "assistant.message",
    "assistant.reasoning",
    "tool.execution_start",
    "tool.execution_complete",
    "assistant.usage",
    "session.usage_info",
    "assistant.turn_end",
    "assistant.idle",
    "session.idle",
    "abort",
    "session.error",
    "session.autopilot_stopped",
    "permission.requested",
    "permission.completed",
    ...QUESTION_TYPES,
    "subagent.started",
    "subagent.completed",
    "subagent.failed",
    "session.compaction_start",
    "session.compaction_complete",
  ]);
  const FAST_FLUSH_TYPES = new Set([
    "user.message", "assistant.turn_start", "assistant.message", "assistant.turn_end",
    "assistant.idle", "session.idle", "abort", "session.error", "session.autopilot_stopped",
    "permission.requested", "permission.completed", ...QUESTION_TYPES,
    "tool.execution_start", "tool.execution_complete",
    "subagent.started", "subagent.completed", "subagent.failed",
  ]);

  // --- State ---
  const state = {
    sessionId: process.env.SESSION_ID || null,
    nativeSessionId: process.env.SESSION_ID || null,
    registered: false,
    base: null, // resolved bridge base url (http://127.0.0.1:PORT)
    token: null, // bearer token
    meta: null, // resolved session metadata (machine/cwd/worktree/...)
    heartbeat: null, // interval handle
    flusher: null, // represented-event flush interval handle
    flushWake: null, // coalesced micro-flush timer handle
    flushAgain: false, // re-arm micro-flush if priority events arrived mid-POST
    pendingEvents: [], // bounded queue of raw SDK events awaiting flush
    eventSessions: new WeakMap(),
    receiptOverflow: false,
    flushing: false, // guard against overlapping flushes
    seenEventIds: new Set(), // event ids already enqueued -- dedup the CLI's redelivery
    seenEventOrder: [], // FIFO of ids bounding seenEventIds (evict oldest past cap)
    inboxPoll: null, // delivery inbox poll interval handle
    inboxWake: null,
    inboxAgain: false,
    questionWake: null,
    lastQuestionReRegisterAt: 0,
    closing: false,
    deliveryEnabled: DELIVERY_DEFAULT_ON, // /peer MUTE toggle (delivery on by default)
    delivering: false, // guard against overlapping inbox drains
    inFlight: new InFlightMessages(), // delivered but not yet recorded by the CLI
    pendingInput: new PendingInputNotice(),
    mainTurn: new MainTurn(), // is the main agent's turn running (not a sub-agent's)?
    lastEventAt: 0, // advanced by the observe-only event handler
    readinessTasks: new Map(),
    questions: null,
    questioning: false,
    deliveryAttention: new DeliveryAttention(),
    observingDelivery: false,
  };
  state.questions = new PendingQuestions({
    onChange: () => { scheduleQuestionPoll(); },
  });

  function extLog(msg) {
    // Best-effort stderr log (captured by the CLI's extension log).
    try {
      process.stderr.write(`[agent-bridge-ext] ${msg}\n`);
    } catch {
      /* ignore */
    }
  }

  // --- Bridge discovery (files written by the local daemon) ---
  // Resolve the active config/runtime root on each lookup so sessions running
  // across a footprint migration follow the selector without restarting.
  function resolveBaseUrl() {
    const host = "127.0.0.1";
    const configDir = resolveBridgeConfigDir();
    // 1) active.json routing table (zero-downtime redeploy port flips live here).
    try {
      const p = join(configDir, "active.json");
      if (existsSync(p)) {
        const data = JSON.parse(readFileSync(p, "utf-8"));
        const port = data?.active?.port;
        if (port) return `http://${host}:${port}`;
      }
    } catch {
      /* fall through */
    }
    // 2) static config.yaml port.
    try {
      const p = join(configDir, "config.yaml");
      if (existsSync(p)) {
        const m = readFileSync(p, "utf-8").match(/^\s*port:\s*(\d+)/m);
        if (m) return `http://${host}:${m[1]}`;
      }
    } catch {
      /* fall through */
    }
    // 3) platform default: the Python client retired the former WSL +1 fallback,
    //    so every platform uses the canonical last-resort port.
    return `http://${host}:9280`;
  }

  function resolveToken() {
    try {
      const p = join(resolveBridgeConfigDir(), "auth.yaml");
      if (existsSync(p)) {
        const m = readFileSync(p, "utf-8").match(/^\s*token:\s*(\S+)/m);
        if (m) return m[1].replace(/^["']|["']$/g, "");
      }
    } catch {
      /* ignore */
    }
    return null;
  }

  // --- Bridge I/O (off the event loop; always best-effort) ---
  // The endpoint re-resolves the address/token after a failed call (see
  // bridge-endpoint.mjs); state.base/state.token mirror it for the guards below.
  let endpoint = null;
  let retainedInbox = null;
  let inboxSelection = null;
  let inboxHealthUntil = 0;
  let legacyControlsActive = false;
  const HEALTH_CACHE_MS = 60_000;
  const HEALTH_RETRY_MS = 2_000;
  const CONTROLS_BACKSTOP_MS = 30_000;
  let lastControlsPollAt = 0;
  const shutdownController = typeof AbortController === "function" ? new AbortController() : null;
  let healthCache = null; // { base, fetchedAt, data }
  let healthInFlight = null;
  let healthBackoff = null;
  let eventRegistration = null;

  async function getCachedHealth() {
    if (!state.base || !state.token) return null;
    const base = state.base;
    const now = Date.now();
    if (healthCache && healthCache.base === base && now - healthCache.fetchedAt < HEALTH_CACHE_MS) {
      return healthCache.data;
    }
    if (healthBackoff?.base === base && now < healthBackoff.until) return null;
    if (healthInFlight && healthInFlight.base === base) {
      return healthInFlight.promise;
    }
    const promise = (async () => {
      const data = await bridgeGetJson("/health");
      if (state.base === base) {
        if (data) {
          healthCache = { base, fetchedAt: Date.now(), data };
          healthBackoff = null;
        } else {
          healthBackoff = { base, until: Date.now() + HEALTH_RETRY_MS };
        }
      }
      return state.base === base ? data : null;
    })().finally(() => {
      if (healthInFlight?.promise === promise) healthInFlight = null;
    });
    healthInFlight = { base, promise };
    return promise;
  }

  function bridgeGetJsonCachedHealth(path) {
    if (path === "/health") return getCachedHealth();
    return bridgeGetJson(path);
  }

  async function producerWire() {
    ensureBridgeEndpoint();
    const base = state.base;
    const health = await getCachedHealth();
    if (!health || state.base !== base || !Number.isSafeInteger(health.protocol_version)) return null;
    return { fenced: health.capabilities?.live_event_producer === 1, expectedBase: base };
  }

  function ensureBridgeEndpoint() {
    endpoint ??= makeBridgeEndpoint({
      resolveBase: resolveBaseUrl, resolveToken, fetchImpl: fetch, log: extLog,
      timeoutMs: HTTP_TIMEOUT_MS,
    });
    state.base = endpoint.ep.base;
    state.token = endpoint.ep.token;
  }

  async function fetchBridge(method, path, body, options) {
    ensureBridgeEndpoint();
    const prevBase = state.base;
    const res = await endpoint.call(method, path, body, options);
    state.base = endpoint.ep.base;
    state.token = endpoint.ep.token;
    if (prevBase && state.base && state.base !== prevBase) {
      healthCache = null;
      healthBackoff = null;
      state.questions.lastEmptyPoll = null;
      state.questions.capability = null;
      scheduleQuestionPoll();
    }
    return res;
  }

  async function bridgeFetch(method, path, body, options) {
    if (!state.base || !state.token) return false;
    try {
      const res = await fetchBridge(method, path, body, options);
      return res.ok;
    } catch {
      return false; // bridge down/unreachable -> degrade silently
    }
  }

  // GET a JSON body from the bridge (returns parsed object, or null on any error).
  async function bridgeGetJson(path) {
    if (!state.base || !state.token) return null;
    try {
      const res = await fetchBridge("GET", path);
      if (!res.ok) return null;
      return await res.json();
    } catch {
      return null;
    }
  }

  async function selectInbox(fromInbox = false) {
    if (RETAINED_INBOX || Date.now() < inboxHealthUntil) return true;
    if (inboxSelection) return inboxSelection;
    if (legacyControlsActive || state.delivering && !fromInbox) return true;
    inboxSelection = (async () => {
      const health = await getCachedHealth();
      if (!Number.isSafeInteger(health?.protocol_version)) return false;
      if (health.protocol_version >= 50 && health.capabilities?.compatible_native_inbox === 1
          && health.capabilities?.native_consumption_inbox === 1) {
        // Keep legacy settlement running until the provider confirms its ACKs.
        // Local consumption alone does not release the original server input.
        if (legacyControlsActive || state.inFlight.pending.size
            || state.inFlight.unacknowledgedConsumed.size) return true;
        RETAINED_INBOX = true;
        extLog("provider selected retained native inbox; legacy ACKs and control effects disabled");
      }
      inboxHealthUntil = Date.now() + HEARTBEAT_MS;
      return true;
    })().finally(() => { inboxSelection = null; });
    return inboxSelection;
  }

  async function retainedBridgeRequest(method, path, body, options) {
    const response = await fetchBridge(method, path, body, options);
    if (!response.ok) {
      const error = new Error(`bridge ${method} ${path} refused (HTTP ${response.status})`);
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  // Session metadata (machine, worktree, ...), resolved off the event loop from
  // load. Registration waits for it -- never readiness: see serializedRegister.
  const lookupMachine = machineLookup(fetchBridge);
  const resolveCurrentMachine = (options) => resolveMachineAsync({ ...options, lookup: lookupMachine });
  const resolveCurrentMetadata = (options) => resolveMetadataAsync({
    ...options, extensionPluginRoot: pluginRoot, nativeConnector,
  });
  const metadataReady = resolveCurrentMetadata({ sessionId: state.sessionId, machineResolver: resolveCurrentMachine })
    .then((meta) => {
      state.meta = meta;
      if (!meta.machine && !meta.receiving_scope_id) extLog("logical machine owner unresolved; session-only registration with bounded retries");
    })
    .catch((e) => extLog(`metadata resolution failed (degrading, session unaffected): ${e.message}`));
  // A worktree or repo the load-time lookup missed is looked up again (with
  // backoff) on heartbeats, once that first lookup settled. That lookup may wait
  // on a slow CLI, so it never holds the liveness registration: whatever it fills
  // in is registered as soon as it lands.
  let metadataSettled = false;
  metadataReady.finally(() => { metadataSettled = true; });
  const refreshMetadata = metadataRefresher(state, resolveCurrentMetadata, Date.now, { log: extLog });
  async function heartbeat() {
    ensureBridgeEndpoint();
    endpoint.refresh();
    state.base = endpoint.ep.base;
    state.token = endpoint.ep.token;
    if (adoptSessionId(state, session.sessionId)) {
      for (const entry of state.readinessTasks.values()) entry.controller.abort();
    }
    if (metadataSettled) {
      refreshMetadata().then((filled) => {
        if (!filled) return undefined;
        extLog(`resolved this session's worktree (${state.meta?.worktree_id || "?"}) after registration`);
        return register();
      }).catch(() => {});
    }
    const ok = await register();
    if (ok) {
      scheduleInboxPoll();
      state.questions.lastEmptyPoll = null;
      scheduleQuestionPoll();
    }
    return ok;
  }

  let lastRegisterRefusal = null;
  const register = serializedRegister(
    state,
    async (id, metadata) => {
      if (!state.base || !state.token) return false;
      try {
        const wire = await producerWire();
        if (!wire) return false;
        const { fenced, expectedBase } = wire;
        const body = { session_id: id, ...processIdentity(), ...metadata,
          ...(fenced ? { qualified_events: true } : {}) };
        const res = await fetchBridge("POST", "/api/v1/live-sessions", body, { expectedBase });
        if (res.ok) {
          eventRegistration = { id, ...wire };
          lastRegisterRefusal = null;
          return true;
        }
        const errBody = await res.json().catch(() => null);
        const detail = errBody?.detail;
        const reason = typeof detail === "object" && detail !== null
          ? (detail.reason || detail.code || null)
          : (typeof detail === "string" ? detail : null);
        if (res.status === 409 && reason === "incarnation_mismatch") {
          extLog(`bridge refused ${id} for this process (another incarnation's row); keeping the registered id`);
          return "rejected";
        }
        const key = `${res.status}:${reason || "unknown"}`;
        if (key !== lastRegisterRefusal) {
          lastRegisterRefusal = key;
          extLog(`live-session registration refused for ${id}: HTTP ${res.status}${reason ? ` (${reason})` : ""}`);
        }
        return false;
      } catch {
        return false; // bridge down/unreachable -> the next heartbeat retries
      }
    },
    (id) => {
      extLog(`registered live session ${id} with local bridge`);
      scheduleInboxPoll();
      state.questions.lastEmptyPoll = null;
      scheduleQuestionPoll();
      if (state.pendingEvents.length > 0) scheduleFastFlush();
    },
    { ready: metadataReady, prepare: () => refreshRegistrationMetadata(state, resolveCurrentMachine) },
  );

  async function deregister(reason = "process_exit") {
    for (const entry of state.readinessTasks.values()) entry.controller.abort();
    // Every id this process registered, once no registration is left in flight
    // (a rename can leave the placeholder's row and the resumed one). An id
    // folded into its successor is already gone; its shutdown/DELETE is a no-op.
    // Each carries this process's identity, so a row another process registered
    // under the id meanwhile is left alone by the bridge.
    const { pid, process_started_at: started } = processIdentity();
    const who = `pid=${encodeURIComponent(pid)}&process_started_at=${encodeURIComponent(started)}`;
    for (const id of await register.close()) {
      const encoded = encodeURIComponent(id);
      const res = await fetchBridge(
        "POST",
        `/api/v1/live-sessions/${encoded}/shutdown`,
        {
          pid,
          process_started_at: started,
          reason,
          source: "extension",
        },
      ).catch(() => null);
      if (!res || res.status === 404 || res.status === 405) {
        await bridgeFetch("DELETE", `/api/v1/live-sessions/${encoded}?${who}`);
      }
    }
  }

  const inputReceipt = (event) => event?.data?.source === "agent-bridge"
    && consumedMessageId(event) !== null;
  let toolHistoryGap = false;
  let gapReported = null;

  function noteDroppedEvent(event) {
    if ((event.type === "tool.execution_start" || event.type === "tool.execution_complete")
      && !event.agentId && !event.data?.agentId && !event.data?.parentToolCallId) {
      toolHistoryGap = true;
    }
  }

  function enqueueEvents(events) {
    for (const event of events) {
      if (!state.eventSessions.has(event)) state.eventSessions.set(event, state.nativeSessionId);
    }
    state.pendingEvents.push(...events);
    while (state.pendingEvents.length > MAX_QUEUE) {
      const ordinary = state.pendingEvents.findIndex((event) => !inputReceipt(event));
      if (ordinary === -1) state.receiptOverflow = true;
      const [dropped] = state.pendingEvents.splice(ordinary === -1 ? 0 : ordinary, 1);
      noteDroppedEvent(dropped);
    }
  }

  function observeDelivery(data) {
    if (data.session_id !== state.nativeSessionId) return;
    enqueueEvents([{ type: "bridge.delivery_observation", data }]);
  }

  function scheduleFastFlush() {
    if (state.closing || !state.sessionId || !state.registered) return;
    if (state.flushing) {
      state.flushAgain = true;
      return;
    }
    if (state.flushWake !== null) return;
    state.flushWake = setTimeout(() => {
      state.flushWake = null;
      flushEvents().catch(() => {});
    }, FAST_FLUSH_MS);
    state.flushWake.unref?.();
  }

  // Ordinary representation remains best-effort. Retry actual root-input evidence
  // under its original session binding; a send reply or hook return is not evidence.
  async function flushEvents() {
    if (state.flushing) return;
    if (!state.sessionId || !state.registered) return;
    const unreportedGap = toolHistoryGap && (
      gapReported?.base !== state.base || gapReported?.sid !== state.sessionId
    );
    if (state.pendingEvents.length === 0 && !unreportedGap) return;
    state.flushing = true;
    state.flushAgain = false;
    let flushedOk = false;
    try {
      const wire = await producerWire();
      if (!wire) return;
      const { fenced, expectedBase } = wire;
      const isRegistered = () => eventRegistration?.id === state.sessionId
        && eventRegistration?.expectedBase === expectedBase && eventRegistration?.fenced === fenced
        && state.base === expectedBase && state.registered;
      if (!isRegistered() && (!await register() || !isRegistered())) return;
      if (state.receiptOverflow) {
        extLog("root-input receipt buffer overflow; original delivery receipts may remain unknown");
        state.receiptOverflow = false;
      }
      const sid = state.eventSessions.get(state.pendingEvents[0]) ?? state.sessionId;
      let count = 0;
      while (count < Math.min(state.pendingEvents.length, FLUSH_BATCH)
          && state.eventSessions.get(state.pendingEvents[count]) === sid) count++;
      const batch = state.pendingEvents.splice(0, count);
      const historyGap = fenced && toolHistoryGap;
      if (batch.length === 0 && !historyGap) return;
      const ok = await bridgeFetch(
        "POST",
        `/api/v1/live-sessions/${encodeURIComponent(sid)}/events`,
        { events: batch, ...(fenced ? { producer: processIdentity() } : {}),
          ...(historyGap ? { history_gap: true } : {}) },
        { expectedBase },
      );
      flushedOk = ok;
      if (ok && historyGap) gapReported = { base: expectedBase, sid };
      if (!ok) {
        for (const event of batch) noteDroppedEvent(event);
        enqueueEvents(batch.filter(inputReceipt));
      }
    } finally {
      state.flushing = false;
      if (flushedOk && state.flushAgain && state.pendingEvents.length > 0 && !state.closing) {
        state.flushAgain = false;
        scheduleFastFlush();
      }
    }
  }

  // Poll the bridge inbox and deliver pending messages into THIS session via
  // session.send (off the CLI event loop, on the poll timer). Delivery is on by
  // default; this does nothing only while the session is MUTED (/peer).
  // Retained providers durably admit the handoff before SDK invocation and
  // settle consumption only from original native input, never a send reply.
  //
  // buildDeliveredSendOptions (delivery.mjs) always sets an explicit
  // `source: "agent-bridge"`, not cosmetic: SendRequest.source is the runtime's
  // own provenance tag (must be `user`, `system`, `command-<id>`,
  // `schedule-<id>`, or `agent-<agent-id>` -- see the generated API docs for
  // SendRequest). Omitting it lets the runtime's admission logic default an
  // immediate/visible send to `source: "user"` (apply_public_send_admission),
  // which makes a bridge-delivered message indistinguishable from the real
  // operator's own live keystrokes at the contention/steering layer -- exactly
  // the collision "prompt control is experimental until single-stream admission
  // is proven" warns about in docs/delegation-contract.md. Tagging every
  // delivery as an explicit `agent-` source keeps it on its own,
  // correctly-arbitrated lane.
  function scheduleInboxPoll() {
    if (state.closing || state.inboxWake !== null) return;
    state.inboxWake = setTimeout(() => {
      state.inboxWake = null;
      pollInbox().catch(() => {});
    }, 0);
    state.inboxWake.unref?.();
  }

  async function pollInbox() {
    if (state.closing) return;
    if (state.delivering) {
      state.inboxAgain = true;
      return;
    }
    if (!state.sessionId || !state.base || !state.token) return;
    if (!RETAINED_INBOX && (!state.deliveryEnabled || !state.registered)) return;
    state.delivering = true;
    state.inboxAgain = false;
    const sid = state.sessionId;
    try {
      if (!await selectInbox(true)) return;
      if (RETAINED_INBOX) {
        const outcome = await retainedInbox.tick(sid, { allowSend: state.deliveryEnabled && state.registered });
        if (outcome === "delivered" && retainedInbox.isLongPolling()) state.inboxAgain = true;
        return;
      }
      await drainInbox(sid, {
        getJson: bridgeGetJson, post: bridgeFetch, session, inFlight: state.inFlight,
        mainTurn: state.mainTurn, log: extLog,
        onPending: (sid, messages) => state.pendingInput.offered(sid, messages),
        onSubmitted: (sid, id) => state.pendingInput.confirmed(sid, id),
        onHeld: (sid, id) => state.pendingInput.held(sid, id),
        pluginReadiness: true, isCurrent: () => state.registered && state.sessionId === sid
          && state.nativeSessionId === sid,
      });
    } finally {
      state.delivering = false;
      if (state.inboxAgain) scheduleInboxPoll();
    }
  }

  // Poll the bridge for session controls (a mode change: what `/autopilot on`
  // does from this terminal) and apply them through the CLI's own RPC
  // (``drainControls`` in delivery.mjs). Controls are polled apart from
  // messages, so they're never delivered as a prompt.
  async function pollControls() {
    if (state.controlling) return;
    if (!state.sessionId || !state.registered) return;
    state.controlling = true;
    lastControlsPollAt = Date.now();
    const sid = state.sessionId;
    try {
      if (!await selectInbox()) return;
      legacyControlsActive = !RETAINED_INBOX;
      await drainControls(sid, {
        getJson: bridgeGetJsonCachedHealth, post: bridgeFetch, session, replayHistory, log: extLog,
        isCurrent: () => state.registered && state.sessionId === sid,
        readinessTasks: state.readinessTasks, readinessOnly: RETAINED_INBOX,
      });
    } finally {
      legacyControlsActive = false;
      state.controlling = false;
    }
  }

  function scheduleQuestionPoll() {
    if (state.closing || state.questionWake !== null) return;
    state.questionWake = setTimeout(() => {
      state.questionWake = null;
      pollQuestionAnswers().catch(() => {});
    }, 0);
    state.questionWake.unref?.();
  }

  async function pollQuestionAnswers() {
    if (state.closing || state.questioning || !state.registered || state.nativeSessionId !== state.sessionId) return;
    state.questioning = true;
    const sid = state.sessionId;
    try {
      await pollQuestions(sid, {
        questions: state.questions, identity: processIdentity(), session,
        request: retainedBridgeRequest,
        getHealth: getCachedHealth,
        endpointKey: () => state.base,
        log: extLog,
        isCurrent: () => state.registered && state.sessionId === sid && state.nativeSessionId === sid,
      });
    } catch (error) {
      if ((error?.status === 404 || error?.status === 409)
        && Date.now() - state.lastQuestionReRegisterAt >= 5_000) {
        state.lastQuestionReRegisterAt = Date.now();
        healthCache = null;
        heartbeat().catch(() => {});
      }
      throw error;
    } finally {
      state.questioning = false;
    }
  }

  // The bridge lost this session's represented history in a restart: send it the
  // tail of the session's own transcript (control:replay-history). The bridge
  // lands it before the live events it held meanwhile, and drops duplicates.
  async function replayHistory(sid) {
    const originalBase = state.base;
    const producer = processIdentity();
    const override = typeof process.env.COPILOT_HOME === "string" ? process.env.COPILOT_HOME.trim() : "";
    const copilotHome = override && isAbsolute(override) ? override : join(homedir(), ".copilot");
    const path = join(copilotHome, "session-state", sid, "events.jsonl");
    let text, fullRead;
    const fh = await open(path, "r");
    try {
      const { size } = await fh.stat();
      const start = Math.max(0, size - REPLAY_MAX_BYTES);
      const buf = Buffer.alloc(size - start);
      const { bytesRead } = await fh.read(buf, 0, buf.length, start);
      text = buf.toString("utf-8", 0, bytesRead);
      fullRead = start === 0 && bytesRead === buf.length;
    } finally {
      await fh.close();
    }
    const { events, complete } = representedTranscript(text, REPRESENT_TYPES);
    let wire = await producerWire();
    if (!wire && state.base === originalBase && !state.closing) {
      // No replay was sent: allow a bounded refresh on the original daemon.
      await new Promise((resolve) => setTimeout(resolve, HEALTH_RETRY_MS));
      if (state.base === originalBase && !state.closing) wire = await producerWire();
    }
    if (!wire || wire.expectedBase !== originalBase || state.closing || state.sessionId !== sid) return false;
    const { fenced, expectedBase } = wire;
    const body = { events, ...(fenced ? { producer, replay_complete: fullRead && complete } : {}) };
    const route = `/api/v1/live-sessions/${encodeURIComponent(sid)}/events?replay=true`;
    const options = { expectedBase, retryOnRefresh: false };
    let ok;
    if (RETAINED_INBOX) {
      const result = await retainedBridgeRequest("POST", route, body, options);
      ok = result?.session_id === sid && result?.replay_accepted === true;
    } else {
      ok = await bridgeFetch("POST", route, body, options);
    }
    extLog(`replayed ${events.length} transcript events of ${sid} to the bridge (${ok ? "ok" : "failed"})`);
    return ok;
  }

  // --- Extension ---
  const pendingInputHook = (input, invocation) => {
    const notice = state.pendingInput.postTool(
      input, invocation, state.nativeSessionId,
      state.deliveryEnabled && state.registered && state.sessionId === state.nativeSessionId,
    );
    if (notice) observeDelivery({
      stage: "hook_notice", source: "pending-input-set-v1",
      session_id: state.nativeSessionId,
      ...(RETAINED_INBOX
        ? { consumer_incarnation: retainedInbox?.consumerIncarnation?.(state.nativeSessionId) } : {}),
      pending_count: state.pendingInput.pending.size,
      incomplete: state.pendingInput.incomplete,
      delivery_path: RETAINED_INBOX ? "retained" : "legacy",
    });
    return notice;
  };
  const session = await joinSession({
    hooks: {
      onPostToolUse: pendingInputHook,
      onPostToolUseFailure: pendingInputHook,
    },
    // /peer -- optional MUTE toggle for message delivery INTO this session.
    // Delivery is ON by default (single-operator mesh; trust is the transport, not
    // a consent prompt) -- this just lets the operator silence a focused session.
    // Mirrors /talk's role as a control, not a gate.
    commands: [
      {
        name: "peer",
        description:
          "Mute/unmute agent-bridge message delivery INTO this session. Delivery " +
          "is on by default (peer/callback messages arrive as attributed user " +
          "turns); use this to silence or re-enable it.",
        handler: async (ctx) => {
          void ctx;
          state.deliveryEnabled = !state.deliveryEnabled;
          const st = state.deliveryEnabled ? "unmuted (ENABLED)" : "MUTED";
          await session.log(
            `agent-bridge peer delivery ${st}` +
              (state.deliveryEnabled
                ? " -- messages sent to this session are injected as attributed " +
                  "user turns."
                : " -- incoming messages will queue but not be delivered until " +
                  "unmuted."),
          );
          if (state.deliveryEnabled) {
            pollInbox().catch(() => {});
          }
        },
      },
    ],
  });

  adoptSessionId(state, session.sessionId);
  if (state.nativeSessionId) {
    state.questions.ensureHydrated(state.nativeSessionId)
      .then(() => { if (state.questions.pending.size > 0) scheduleQuestionPoll(); })
      .catch(() => {});
  }

  retainedInbox = createRetainedInbox({
    session: createDeliverySession(session), request: retainedBridgeRequest,
    getHealth: getCachedHealth,
    receivingApi: "native-sdk-v1",
    mainTurn: state.mainTurn,
    replayHistory,
    cwd: () => state.meta?.cwd, isCurrent: (sid) => state.sessionId === sid,
    canSend: () => state.deliveryEnabled && state.registered, log: extLog,
    onPending: (sid, messages) => state.pendingInput.offered(sid, messages),
    onSubmitted: (sid, id) => state.pendingInput.confirmed(sid, id),
    onConsumed: (sid, id) => state.pendingInput.confirmed(sid, id),
    onHeld: (sid, id) => state.pendingInput.held(sid, id),
    onObservation: observeDelivery,
    onReadinessControlsPending: () => { pollControls().catch(() => {}); },
    longPollSignal: shutdownController?.signal ?? null,
    sourceAllowed: (source) => source === "agent-bridge" || isRemoteDriverSource(source),
    ...(process.env.AGENT_BRIDGE_RECEIVING_PLUGIN_ROOT
      ? {
        portableLaunch: process.env.AGENT_BRIDGE_PORTABLE_ATTEMPT || null,
        validateSendContext: () => selectedLoadout(session, {
          pluginRoot: process.env.AGENT_BRIDGE_REMOTE_DRIVER_ROOT,
          expectedSessionId: process.env.AGENT_BRIDGE_NATIVE_SESSION_ID,
          cwd: process.cwd(),
          bridgePluginRoot: process.env.AGENT_BRIDGE_RECEIVING_PLUGIN_ROOT,
          extensionPluginRoot: pluginRoot,
          nativeConnector,
          ...(nativeConnector === undefined ? {} : { extensionPid: process.pid }),
        }),
      } : {}),
  });
  if (RETAINED_INBOX) {
    extLog("retained inbox selected explicitly; legacy message ACKs and control effects disabled");
  }

  // Observe-only, non-blocking: the ONLY work done on the CLI event loop. Just
  // note that the session is alive and follow its session id (a missing env var,
  // or a resume that renamed the conversation). No I/O, no await -- returns immediately (hot-potato). Bridge writes
  // happen on the heartbeat timer below. Phase 5 will extend this to buffer
  // events into a bounded queue that a decoupled flusher drains to the bridge.
  session.on((event) => {
    try {
      state.lastEventAt = Date.now();
      state.inFlight.observe(event);
      state.pendingInput.observe(event, state.nativeSessionId);
      const idle = state.mainTurn.observe(event);
      if (!isSubAgentEvent(event) && adoptSessionId(state, session.sessionId || event?.sessionId)) {
        for (const entry of state.readinessTasks.values()) entry.controller.abort();
        // A late id, or a resume that renamed this conversation: register it
        // off the event loop (the bridge folds a renamed placeholder into it).
        setTimeout(() => register().catch(() => {}), 0);
      }
      if (idle) {
        retainedInbox?.wake?.();
        scheduleInboxPoll();
      }
      state.questions.observe(event, state.nativeSessionId);
      state.deliveryAttention.observe(event, state.nativeSessionId);
      // Represent (Phase 5): enqueue whitelisted events for the flusher. This is
      // pure in-memory bookkeeping -- NO I/O, NO await, NO translation (the bridge
      // translates) -- so the hot-potato rule holds. Bounded overflow sheds
      // ordinary representation before root-input receipt evidence.
      const type = event?.type;
      if (type === "session.shutdown" && !isSubAgentEvent(event)) {
        // Immediate off-loop shutdown notification so bridge/hub/UI drop the
        // live session without waiting for heartbeat expiry.
        setTimeout(() => { shutdown("session_shutdown"); }, 0);
        return;
      }
      if (type && REPRESENT_TYPES.has(type)) {
        // Redelivery dedup (load-bearing): the CLI runtime delivers each
        // session.event to this handler once per live-session subscription it
        // holds for the session -- and those accrue across reconnects -- so one
        // logical event arrives N times carrying the SAME stable event.id. Left
        // unchecked, the represented stream fans a single message out to N copies
        // (the on-disk transcript is deduped by this same id and shows exactly
        // one). Drop any id we have already enqueued; fall through only for an
        // event with no id (can't dedup -> honest 1x best-effort).
        const eventId = event?.id;
        if (eventId != null) {
          if (state.seenEventIds.has(eventId)) return; // a redelivery -- skip
          state.seenEventIds.add(eventId);
          state.seenEventOrder.push(eventId);
          if (state.seenEventOrder.length > SEEN_EVENT_CAP) {
            state.seenEventIds.delete(state.seenEventOrder.shift());
          }
        }
        retainedInbox?.observe(state.nativeSessionId, event);
        // Forward the id so the bridge can dedup too (defense-in-depth) and any
        // consumer has the event's stable identity.
        // The envelope's agentId marks a sub-agent's event (absent for the main
        // agent), so the bridge never mistakes background sub-agent activity
        // for the session's own turn.
        enqueueEvents([representedEvent(event)]);
        if (FAST_FLUSH_TYPES.has(type)) scheduleFastFlush();
      }
    } catch {
      /* never throw out of an event handler */
    }
  });

  // --- Load-time initialization (runs once; async work off the event loop) ---
  try {
    ensureBridgeEndpoint();
    // state.meta starts unset -- metadataReady (above) fills it in the
    // background. Deliberately NOT awaited here: this whole init block must
    // finish (and the extension report ready) without waiting on any child
    // process. Registration alone waits for it (it carries this process's
    // identity, processIdentity(), and spreads `...(state.meta || {})`), so a
    // placeholder is registered with its machine and worktree and a resume
    // that renames it can fold it in. A failed lookup registers without them.

    if (!state.token) {
      extLog("no local agent-bridge auth token found; heartbeat will retry registration");
    }
    // Initial registration + periodic heartbeat. The heartbeat is the liveness
    // signal (refreshes updated_at); the bridge reaps rows that go stale, so an
    // ungraceful CLI exit is handled even if deregister never runs.
    register().catch((e) => extLog(`initial register failed: ${e.message}`));
    state.heartbeat = setInterval(() => {
      heartbeat().catch(() => {});
    }, HEARTBEAT_MS);
    // Don't let the heartbeat timer keep the CLI process alive on shutdown.
    if (state.heartbeat.unref) state.heartbeat.unref();
    // Decoupled represented-event flusher (Phase 5): drains the queue the event
    // handler fills, off the CLI event loop, best-effort. Unref'd so it never
    // pins the process open on exit.
    state.flusher = setInterval(() => {
      flushEvents().catch(() => {});
    }, FLUSH_MS);
    if (state.flusher.unref) state.flusher.unref();
    // Delivery inbox poll (Phase 2): checks the bridge for messages to inject.
    // Always ticking; delivers unless the session is muted (/peer), so the mute
    // takes effect at runtime with no restart. Off the event loop, unref'd,
    // best-effort.
    state.inboxPoll = setInterval(() => {
      pollInbox().catch(() => {});
      const longPolling = RETAINED_INBOX && state.deliveryEnabled && state.registered
        && retainedInbox?.isLongPolling?.();
      if (!longPolling || Date.now() - lastControlsPollAt >= CONTROLS_BACKSTOP_MS) {
        pollControls().catch(() => {});
      }
      pollQuestionAnswers().catch(() => {});
      if (!state.observingDelivery && state.registered) {
        state.observingDelivery = true;
        const sid = state.sessionId;
        publishDeliveryAttention({
          sid, attention: state.deliveryAttention, identity: processIdentity(),
          muted: !state.deliveryEnabled, request: retainedBridgeRequest,
          getHealth: getCachedHealth,
          isCurrent: () => state.registered && state.sessionId === sid && state.nativeSessionId === sid,
        }).catch(() => {}).finally(() => { state.observingDelivery = false; });
      }
    }, INBOX_POLL_MS);
    if (state.inboxPoll.unref) state.inboxPoll.unref();
  } catch (e) {
    extLog(`init error (degrading, session unaffected): ${e.message}`);
  }

  // --- Best-effort immediate shutdown notify on exit (staleness reaping is backstop) ---
  let shutdownPromise = null;
  function shutdown(reason = "process_exit") {
    if (shutdownPromise) return shutdownPromise;
    try {
      state.closing = true;
      shutdownController?.abort();
      if (state.inboxWake !== null) {
        clearTimeout(state.inboxWake);
        state.inboxWake = null;
      }
      if (state.questionWake !== null) {
        clearTimeout(state.questionWake);
        state.questionWake = null;
      }
      if (state.flushWake !== null) {
        clearTimeout(state.flushWake);
        state.flushWake = null;
      }
      retainedInbox?.close();
      if (state.heartbeat) {
        clearInterval(state.heartbeat);
        state.heartbeat = null;
      }
      if (state.flusher) {
        clearInterval(state.flusher);
        state.flusher = null;
      }
      if (state.inboxPoll) {
        clearInterval(state.inboxPoll);
        state.inboxPoll = null;
      }
      // One best-effort final drain so the tail's last events aren't lost, then
      // explicit shutdown/deregister (staleness reaping is the secondary backstop).
      flushEvents().catch(() => {});
      shutdownPromise = deregister(reason).catch(() => {});
    } catch {
      shutdownPromise = Promise.resolve();
    }
    return shutdownPromise;
  }
  process.once("SIGINT", () => { shutdown("sigint"); });
  process.once("SIGTERM", () => { shutdown("sigterm"); });
  process.once("SIGHUP", () => {
    const done = shutdown("sighup");
    const timer = setTimeout(() => {}, 300);
    timer.unref?.();
    Promise.race([done, new Promise((resolve) => setTimeout(resolve, 300).unref?.())]).finally(() => {
      if (process.listenerCount("SIGHUP") === 0) {
        try { process.kill(process.pid, "SIGHUP"); } catch { /* ignore */ }
      }
    });
  });
  process.once("beforeExit", () => { shutdown("before_exit"); });

  // Announce once per session, not once per extension-host start (announce.mjs).
  if (firstLoadThisSession(state.sessionId)) {
    await session.log("agent-bridge live-session extension loaded");
  }
  return session;
}
