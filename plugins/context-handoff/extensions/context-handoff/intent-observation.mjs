import { IntentCorpus, classifyIntent, intentReferenceFacts, INTENT_RESEARCH_DIRECTIVE } from "./intent-corpus.mjs";
import { formatIntentOutline } from "./intent-outline.mjs";

export function registerIntentObservation(session, state, {
  createCorpus = (cwd, sessionId) => new IntentCorpus(cwd, { sessionId }),
  readGoal = async () => ({ status: "unbound", goal: null }),
  allowAutomaticReplay = async () => true,
  resolveCwd = (cwd) => cwd,
} = {}) {
  const corpora = new Map();
  const pending = new Map();
  const cached = new Map();
  const unsubscribers = [];
  let disposed = false;
  let delivery = Promise.resolve();
  let latest = null;
  let failures = 0;
  const warned = { capture: false, read: false, delivery: false };
  let startupPending = true;
  let scopedSessionId = session.sessionId || state.sessionId || null;
  function resolveScope() {
    const sid = session.sessionId || state.sessionId;
    if (!sid || sid === scopedSessionId) return;
    const previousCwd = state.cwd || process.cwd();
    const cwd = resolveCwd(previousCwd, sid);
    state.cwd = cwd;
    state.sessionId = sid;
    scopedSessionId = sid;
    startupPending = true;
    for (const item of pending.values()) {
      if (!item.input.sessionId && item.cwd === previousCwd) item.cwd = cwd;
    }
  }
  const scopeKey = (cwd, sid = session.sessionId || state.sessionId) => JSON.stringify([cwd, sid]);
  function corpus(cwd, sid = session.sessionId || state.sessionId) {
    const key = scopeKey(cwd, sid);
    if (!corpora.has(key)) corpora.set(key, createCorpus(cwd, sid));
    return corpora.get(key);
  }
  function warn(kind) {
    if (warned[kind]) return;
    warned[kind] = true;
    try {
      session.log("[Context Handoff] Intent continuity unavailable; retained inputs will be retried " +
        "at the next lifecycle boundary. Do not assume prompt history was preserved.", { level: "warning" });
    } catch { /* a disconnected log sink must not discard pending capture */ }
  }
  function retry() {
    resolveScope();
    let failed = false;
    for (const [key, item] of pending) {
      if (item.blocked) continue;
      const { cwd, input } = item;
      if (!input.sessionId) input.sessionId = session.sessionId || state.sessionId || null;
      try { corpus(cwd, input.sessionId).capture(input); pending.delete(key); }
      catch (error) {
        failed = true;
        if (error.message === "intent-event-identity-conflict") item.blocked = true;
        failures++; warn("capture");
      }
    }
    if (!failed && pending.size === 0) warned.capture = false;
  }
  function capture(event) {
    if (disposed) return;
    resolveScope();
    const input = classifyIntent(event, session.sessionId || state.sessionId);
    if (!input) return;
    const cwd = state.cwd || process.cwd();
    const key = JSON.stringify([cwd, input.sessionId, input.eventId]);
    if (pending.has(key) && JSON.stringify(pending.get(key).input) !== JSON.stringify(input)) {
      failures++;
      warn("capture");
      return;
    }
    pending.set(key, { cwd, input });
    retry();
    if (startupPending) void replay("startup-or-reconnect");
  }
  async function facts(cwd) {
    retry();
    cwd ||= state.cwd || process.cwd();
    let goal;
    try {
      goal = session.sessionId || state.sessionId
        ? await readGoal(cwd, session.sessionId || state.sessionId)
        : { status: "unqualified", goal: null, reason: "session identity is not yet available" };
    }
    catch { goal = { status: "unavailable", goal: null }; }
    try {
      const snapshot = corpus(cwd).snapshot();
      const page = snapshot ? corpus(cwd).page(snapshot.id) : null;
      warned.read = false;
      const data = { status: pending.size ? "incomplete" : "available", goal, corpus: snapshot, page,
        sessionId: session.sessionId || state.sessionId,
        ...intentReferenceFacts(corpus(cwd)),
        pendingInputs: pending.size, failures, directive: INTENT_RESEARCH_DIRECTIVE };
      cached.set(scopeKey(cwd), data);
      return data;
    } catch {
      failures++;
      warn("read");
      return { status: "unavailable", goal, corpus: null, page: null,
        pendingInputs: pending.size, failures, directive: INTENT_RESEARCH_DIRECTIVE,
        instruction: "Intent storage is unavailable; continue the handoff without claiming history was read." };
    }
  }
  function replay(reason) {
    if (disposed) return delivery;
    resolveScope();
    if (!session.sessionId && !state.sessionId) { startupPending = true; return delivery; }
    startupPending = false;
    const cwd = state.cwd || process.cwd();
    const sid = session.sessionId || state.sessionId;
    delivery = delivery.catch(() => {}).then(async () => {
      if (disposed) return;
      const scopeChanged = () => {
        if ((state.cwd || process.cwd()) === cwd
            && (session.sessionId || state.sessionId) === sid) return false;
        startupPending = true;
        return true;
      };
      if (scopeChanged()) return;
      if (!await allowAutomaticReplay()) { startupPending = true; return; }
      if (disposed || scopeChanged()) return;
      const data = await facts(cwd);
      if (disposed || scopeChanged()) return;
      const unavailableReference = data.goal?.status === "unavailable" && data.goal?.ref;
      if (disposed || (!data.corpus?.count && !data.goal?.goal && !data.pendingInputs && !data.references?.length
          && data.status !== "unavailable" && !data.goal?.path && !unavailableReference)) return;
      const prompt = [
        `<intent-continuity reason="${reason}">`,
        formatIntentOutline(data),
        "</intent-continuity>",
      ].join("\n\n");
      await session.send({ prompt, source: "system", mode: "immediate",
        displayPrompt: "Goal and on-demand recovery pointers" });
      warned.delivery = false;
      if (disposed || scopeChanged()) return;
      latest = { reason, ...data };
    }).catch(() => { startupPending = true; failures++; warn("delivery"); });
    return delivery;
  }
  for (const [event, handler] of [
    ["user.message", capture],
    ["session.context_cleared", (event) => { if (!event.agentId) void replay("context-cleared"); }],
    ["session.compaction_complete", (event) => {
      if (!event.agentId && event.data?.success) void replay("compaction-complete");
    }],
    ["session.idle", () => { if (!disposed && pending.size) retry(); }],
    ["tool.execution_complete", (event) => {
      if (!disposed && !event.agentId && pending.size) retry();
    }],
    ["tool.execution_start", (event) => {
      if (!event.agentId && startupPending) void replay("startup-or-reconnect");
    }],
  ]) {
    const unsubscribe = session.on(event, handler);
    if (typeof unsubscribe === "function") unsubscribers.push(unsubscribe);
  }
  const observation = {
    facts,
    resolveScope,
    emergencyFacts(cwd = state.cwd || process.cwd()) {
      const key = scopeKey(cwd);
      const data = cached.get(key);
      return {
        status: "cached-unqualified",
        goal: { status: "unqualified", goal: null,
          ref: data?.goal?.ref ?? null, path: data?.goal?.path ?? null },
        corpus: data?.corpus ?? null, page: data?.page ?? null,
        corpusPath: corpora.get(key)?.home ?? null,
        sessionId: session.sessionId || state.sessionId,
        references: data?.references ?? [],
        referenceStatus: data?.referenceStatus ?? "unqualified",
        pendingInputs: pending.size, failures, directive: INTENT_RESEARCH_DIRECTIVE,
        instruction: "Emergency cached pointers only; current Goal and corpus freshness are unqualified. " +
          "Consult relevant sources on demand; cached pages may omit later inputs.",
      };
    },
    replay,
    page(snapshot, cursor) {
      resolveScope();
      return corpus(state.cwd || process.cwd()).page(snapshot, cursor);
    },
    get latest() { return latest; },
    get pendingInputs() { return pending.size; },
    async settle() { await delivery; },
    async dispose() {
      disposed = true;
      for (const unsubscribe of unsubscribers) unsubscribe();
      await delivery;
    },
  };
  return observation;
}
