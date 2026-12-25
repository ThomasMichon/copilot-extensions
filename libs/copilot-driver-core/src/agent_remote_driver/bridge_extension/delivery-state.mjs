import { randomUUID } from "node:crypto";
import { isSubAgentEvent } from "./delivery.mjs";

// Joining mid-turn does not establish that an earlier question is absent.
export class DeliveryAttention {
  constructor() {
    this.reset(null);
  }

  reset(sessionId) {
    this.sessionId = sessionId;
    this.generation = randomUUID();
    this.complete = false;
    this.pending = new Map();
    this.capability = null;
    this.lastPublished = null;
  }

  observe(event, sessionId) {
    if (sessionId !== this.sessionId) this.reset(sessionId);
    if (!sessionId || isSubAgentEvent(event)) return;
    const type = event?.type;
    const data = event?.data || {};
    if (type === "session.idle" || type === "assistant.idle") {
      this.pending.clear();
      this.complete = true;
      return;
    }
    const family = {
      "elicitation.requested": "question", "user_input.requested": "question",
      "permission.requested": "permission",
    }[type];
    if (family && typeof data.requestId === "string" && data.requestId) {
      this.pending.set(data.requestId, family);
      if (this.pending.size > 64) {
        this.pending.delete(this.pending.keys().next().value);
        this.complete = false;
      }
    }
    if (["elicitation.completed", "user_input.completed", "permission.completed"].includes(type)) {
      this.pending.delete(data.requestId);
    }
  }

  snapshot(identity, muted) {
    return {
      ...identity, generation: this.generation, complete: this.complete, muted,
      pending: [...new Set(this.pending.values())].sort(),
    };
  }
}

// Keep below the daemon's 15s freshness TTL (live_delivery_state.py).
export const DELIVERY_STATE_REPUBLISH_MS = 10_000;
export const DELIVERY_STATE_CAPABILITY_RECHECK_MS = 30_000;

export async function publishDeliveryAttention({
  sid, attention, identity, muted, request, isCurrent = () => true,
  getHealth = null, now = Date.now,
  republishMs = DELIVERY_STATE_REPUBLISH_MS,
}) {
  if (!sid || attention.sessionId !== sid || !isCurrent()) return;
  const body = attention.snapshot(identity, muted);
  const fingerprint = JSON.stringify(body);
  if (attention.lastPublished?.fingerprint === fingerprint
      && now() - attention.lastPublished.at < republishMs) return;
  if (!attention.capability
      || now() - attention.capability.checkedAt >= DELIVERY_STATE_CAPABILITY_RECHECK_MS) {
    const health = getHealth ? await getHealth() : await request("GET", "/health");
    if (!health || typeof health !== "object") return;
    attention.capability = {
      supported: health.capabilities?.live_delivery_observation === 1,
      checkedAt: now(),
    };
  }
  if (!attention.capability.supported || !isCurrent()) return;
  await request(
    "POST", `/api/v1/live-sessions/${encodeURIComponent(sid)}/delivery-state`,
    body,
  );
  if (isCurrent()) attention.lastPublished = { fingerprint, at: now() };
}
