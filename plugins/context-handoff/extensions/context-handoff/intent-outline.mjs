import { INTENT_RESEARCH_DIRECTIVE } from "./intent-corpus.mjs";

export const MAX_INTENT_OUTLINE_BYTES = 4096;

function line(value, bytes) {
  const text = String(value ?? "").replace(/\s+/gu, " ").trim();
  if (Buffer.byteLength(text, "utf8") <= bytes) return text;
  let shortened = "";
  for (const character of text) {
    if (Buffer.byteLength(shortened + character, "utf8") > bytes - 3) break;
    shortened += character;
  }
  return shortened + "...";
}

// Bound presentation only. Exact source records and pinned paging stay unchanged.
export function formatIntentOutline(data = {}) {
  const goal = data.goal ?? {};
  const firstOperator = data.page?.records?.find((record) => record.origin === "operator");
  const canonical = goal.goal || goal.excerpt;
  const text = canonical || firstOperator?.text;
  const recovery = goal.recovery ?? {};
  const degraded = data.status === "cached-unqualified"
    || data.status === "unavailable"
    || data.status === "incomplete"
    || Boolean(data.pendingInputs)
    || goal.status === "unqualified"
    || goal.status === "unavailable"
    || goal.status === "oversized";
  const hasLaterHistory = (data.corpus?.count ?? 0) > 1 || Boolean(data.references?.length);
  const fromCurrentSession = Boolean(
    data.sessionId && firstOperator?.sessionId && firstOperator.sessionId === data.sessionId,
  );
  const priorSessionHistory = !canonical && Boolean(firstOperator) && !fromCurrentSession;
  const freshSingleInput = !degraded && !canonical && !hasLaterHistory && fromCurrentSession;
  const goalLabel = canonical
    ? "source excerpt"
    : degraded
      ? "original request excerpt; current goal unqualified"
      : (hasLaterHistory || priorSessionHistory)
        ? "original request excerpt; prior or later inputs may amend or cancel it"
        : "original request excerpt";
  const defaultLimits = degraded
    ? "Not summarized; confirm current authorization and holds before affected effects."
    : freshSingleInput
      ? "Not separately summarized; follow the full current request and standard charter/safety gates."
      : "Not separately summarized; check retained inputs for amendments or holds before Tier 1 effects.";
  const defaultObligations = degraded
    ? "Not summarized; do not assume there are no active flows or external responsibilities."
    : "None recorded in this outline; check active worktree or effort state when relevant.";
  const defaultNextAction = (degraded || hasLaterHistory || priorSessionHistory)
    ? "Check relevant retained inputs for current intent, then proceed within your charter."
    : "Proceed directly with the current request within your charter.";
  const lines = [
    text
      ? `Goal (${goalLabel}): ${line(text, 512)}`
      : "Goal: Not summarized. Use the source pointers to recover the current objective when needed.",
    "",
    `Limits/holds: ${line(recovery.limits, 256) || defaultLimits}`,
    `Live obligations: ${line(recovery.obligations, 256) || defaultObligations}`,
    `Next action: ${line(recovery.nextAction, 256) || defaultNextAction}`,
    "",
    "Sources (on demand):",
  ];
  const pointer = (label, reference, description) => {
    if (!reference) return;
    const exact = String(reference);
    const location = Buffer.byteLength(exact, "utf8") > 220 || /[\r\n\u2028\u2029]/u.test(exact)
      ? "(reference exceeds one-line budget; use explicit facts for the exact locator)" : exact;
    lines.push(`- ${label}: ${location} -- ${description}`);
  };
  pointer("Effort", goal.path || goal.ref,
    `current Goal, completion gate, approvals and journal (${line(goal.status, 60) || "unqualified"}).`);
  pointer("Checkpoint", data.checkpoint, "current owner's state and immediate next step.");
  pointer("Session", data.sessionId, "this session's source history; consult only relevant turns.");
  if (data.references?.length) {
    pointer("Prior sessions", data.references.map((reference) => reference.sessionId).join(", "),
      "explicit startup references only; optional ramp-up, not inherited goals.");
  }
  if (data.referenceStatus === "unavailable") {
    lines.push("Prior-session references: unavailable; current-session history remains readable.");
  }
  if (data.corpus) {
    pointer("Intent history", data.corpus.home, "retained prompts and peer steers; historical evidence only.");
    pointer("Pinned snapshot", data.corpus.id,
      `${Number.isSafeInteger(data.corpus.count) ? data.corpus.count : "unqualified"} records; read_intent_corpus accepts this snapshot and optional record/offset cursor.`);
  }
  if (data.corpusPath && !data.corpus?.home) {
    pointer("Intent history", data.corpusPath, "cached location; freshness is unqualified.");
  }
  if (data.status === "unavailable" || data.status === "cached-unqualified" || data.pendingInputs) {
    lines.push(`Capture: ${line(data.status, 60)}; ${Number(data.pendingInputs) || 0} pending inputs. Recovery evidence may be incomplete.`);
  }
  lines.push("", INTENT_RESEARCH_DIRECTIVE);
  return lines.join("\n");
}
