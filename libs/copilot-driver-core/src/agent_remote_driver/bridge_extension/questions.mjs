import { randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { lstat, open, readdir, rename, unlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { defaultStateRoot } from "./announce.mjs";
import { isSubAgentEvent } from "./delivery.mjs";

export const QUESTION_TYPES = [
  "elicitation.requested", "elicitation.completed",
  "user_input.requested", "user_input.completed",
];

export const PENDING_QUESTIONS_SIDECAR = "agent-bridge-pending-questions.json";
const PENDING_QUESTIONS_SCHEMA_VERSION = 1;
const PENDING_QUESTIONS_MAX_BYTES = 128 * 1024;
const RECOVERY_TRANSCRIPT_MAX_BYTES = 2 * 1024 * 1024;
const RECOVERY_SCAN_MAX_BYTES = 128 * 1024 * 1024;
const RECOVERY_SCAN_CHUNK_BYTES = 256 * 1024;
const MAX_JOURNAL_SUBDIRS = 64;
const MAX_JOURNAL_FILES = 256;
const MAX_JOURNAL_STATS = 512;
const MAX_JOURNAL_FILE_BYTES = 16 * 1024;
const MAX_RESOLVED_IDS = 64;

const METHODS = {
  elicitation: "handlePendingElicitation",
  user_input: "handlePendingUserInput",
};

const safeSegment = (value) => typeof value === "string"
  && /^[A-Za-z0-9._-]{1,160}$/.test(value) && value !== "." && value !== "..";

async function readBoundedFile(path, maxBytes) {
  let handle;
  try {
    const info = await lstat(path);
    if (!info.isFile() || info.isSymbolicLink() || info.size > maxBytes) return null;
    handle = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > maxBytes) return null;
    const buf = Buffer.alloc(stat.size);
    let offset = 0;
    while (offset < buf.length) {
      const { bytesRead } = await handle.read(buf, offset, buf.length - offset, null);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    return buf.subarray(0, offset).toString("utf-8");
  } catch {
    return null;
  } finally {
    if (handle) await handle.close().catch(() => {});
  }
}

async function readTranscriptRecoveryState(sessionDir) {
  const transcriptPath = join(sessionDir, "events.jsonl");
  let handle;
  let text = null;
  let seeked = false;
  try {
    const info = await lstat(transcriptPath);
    if (!info.isFile() || info.isSymbolicLink()) return null;
    handle = await open(transcriptPath, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
    const stat = await handle.stat();
    if (!stat.isFile()) return null;
    const start = Math.max(0, stat.size - RECOVERY_TRANSCRIPT_MAX_BYTES);
    seeked = start > 0;
    const length = stat.size - start;
    const buf = Buffer.alloc(length);
    let offset = 0;
    while (offset < length) {
      const { bytesRead } = await handle.read(buf, offset, length - offset, start + offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    text = buf.subarray(0, offset).toString("utf-8");
  } catch {
    return null;
  } finally {
    if (handle) await handle.close().catch(() => {});
  }
  const openAskUsers = new Map();
  const completedToolCallIds = new Set();
  const recordedRequestIds = new Set();
  let sawSessionClear = false;
  let currentTurnId = null;
  const lines = text.split(/\r?\n/);
  const firstIndex = seeked ? 1 : 0;
  for (let i = firstIndex; i < lines.length; i++) {
    const line = lines[i].trim();
    if (!line) continue;
    let event;
    try {
      event = JSON.parse(line);
    } catch {
      continue;
    }
    if (!event || typeof event !== "object" || isSubAgentEvent(event)) continue;
    const data = event.data && typeof event.data === "object" ? event.data : {};
    if (event.type === "assistant.turn_start" && typeof data.turnId === "string" && safeSegment(data.turnId)) {
      currentTurnId = data.turnId;
      continue;
    }
    if (["abort", "session.idle", "assistant.idle", "session.shutdown"].includes(event.type)) {
      openAskUsers.clear();
      sawSessionClear = true;
      continue;
    }
    if (event.type === "tool.execution_start" && data.toolName === "ask_user"
      && typeof data.toolCallId === "string" && data.toolCallId) {
      const args = data.arguments && typeof data.arguments === "object" ? data.arguments : {};
      const turnId = typeof data.turnId === "string" && safeSegment(data.turnId)
        ? data.turnId : currentTurnId;
      openAskUsers.set(data.toolCallId, {
        tool_call_id: data.toolCallId,
        turn_id: turnId,
        message: String(args.message ?? args.question ?? "").slice(0, 16000),
        requested_schema: args.requestedSchema && typeof args.requestedSchema === "object"
          ? args.requestedSchema : null,
        choices: Array.isArray(args.choices) ? args.choices.slice(0, 100) : null,
        allow_freeform: args.allowFreeform !== false,
        elicitation_source: args.elicitationSource ?? null,
        mode: args.mode,
      });
      continue;
    }
    if (event.type === "tool.execution_complete" && typeof data.toolCallId === "string" && data.toolCallId) {
      completedToolCallIds.add(data.toolCallId);
      openAskUsers.delete(data.toolCallId);
      continue;
    }
    if (event.type === "human_response.recorded") {
      if (typeof data.requestId === "string" && data.requestId) recordedRequestIds.add(data.requestId);
      if (typeof data.toolCallId === "string" && data.toolCallId) {
        completedToolCallIds.add(data.toolCallId);
        openAskUsers.delete(data.toolCallId);
      }
      continue;
    }
    if ((event.type === "elicitation.completed" || event.type === "user_input.completed")
      && typeof data.requestId === "string" && data.requestId) {
      recordedRequestIds.add(data.requestId);
    }
  }
  return { openAskUsers, completedToolCallIds, recordedRequestIds, truncated: seeked, sawSessionClear };
}

async function verifyTargetsInFullTranscript(sessionDir, targetToolCallIds, targetRequestIds) {
  if (targetToolCallIds.size === 0) return { openToolCallIds: new Set(), verified: true };
  const transcriptPath = join(sessionDir, "events.jsonl");
  let handle;
  try {
    const info = await lstat(transcriptPath);
    if (!info.isFile() || info.isSymbolicLink() || info.size > RECOVERY_SCAN_MAX_BYTES) {
      return { openToolCallIds: new Set(), verified: false };
    }
    handle = await open(transcriptPath, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
    const stat = await handle.stat();
    if (!stat.isFile() || stat.size > RECOVERY_SCAN_MAX_BYTES) {
      return { openToolCallIds: new Set(), verified: false };
    }
    const openToolCallIds = new Set();
    const needles = [...targetToolCallIds, ...targetRequestIds];
    const clearTokens = ['"abort"', '"session.idle"', '"assistant.idle"', '"session.shutdown"'];
    const buf = Buffer.alloc(RECOVERY_SCAN_CHUNK_BYTES);
    let carry = "";
    let pos = 0;
    while (pos < stat.size) {
      const toRead = Math.min(RECOVERY_SCAN_CHUNK_BYTES, stat.size - pos);
      const { bytesRead } = await handle.read(buf, 0, toRead, pos);
      if (!bytesRead) break;
      pos += bytesRead;
      const chunk = carry + buf.subarray(0, bytesRead).toString("utf-8");
      const lines = chunk.split(/\r?\n/);
      carry = pos < stat.size ? (lines.pop() ?? "") : "";
      for (const rawLine of lines) {
        const line = rawLine.trim();
        if (!line) continue;
        const interesting = needles.some((token) => line.includes(token))
          || clearTokens.some((token) => line.includes(token));
        if (!interesting) continue;
        let event;
        try {
          event = JSON.parse(line);
        } catch {
          continue;
        }
        if (!event || typeof event !== "object" || isSubAgentEvent(event)) continue;
        const data = event.data && typeof event.data === "object" ? event.data : {};
        if (["abort", "session.idle", "assistant.idle", "session.shutdown"].includes(event.type)) {
          openToolCallIds.clear();
          continue;
        }
        if (event.type === "tool.execution_start" && data.toolName === "ask_user"
          && typeof data.toolCallId === "string" && targetToolCallIds.has(data.toolCallId)) {
          openToolCallIds.add(data.toolCallId);
        } else if (event.type === "tool.execution_complete"
          && typeof data.toolCallId === "string") {
          openToolCallIds.delete(data.toolCallId);
        } else if (event.type === "human_response.recorded") {
          if (typeof data.toolCallId === "string") openToolCallIds.delete(data.toolCallId);
        }
      }
    }
    return { openToolCallIds, verified: true };
  } catch {
    return { openToolCallIds: new Set(), verified: false };
  } finally {
    if (handle) await handle.close().catch(() => {});
  }
}

async function readJournalRequests(sessionDir, sessionId, openAskUsers, excludedRequestIds) {
  if (openAskUsers.size === 0) return { recovered: [], resolvedToolCalls: new Set() };
  const journalRoot = join(sessionDir, "input-request-journal");
  let rootInfo;
  try {
    rootInfo = await lstat(journalRoot);
    if (!rootInfo.isDirectory() || rootInfo.isSymbolicLink()) {
      return { recovered: [], resolvedToolCalls: new Set() };
    }
  } catch {
    return { recovered: [], resolvedToolCalls: new Set() };
  }
  const bestByToolCall = new Map();
  let filesScanned = 0;
  let statsUsed = 0;
  const visitedDirs = new Set();

  async function inspectFile(full, mtime) {
    if (filesScanned >= MAX_JOURNAL_FILES) return;
    filesScanned++;
    const raw = await readBoundedFile(full, MAX_JOURNAL_FILE_BYTES);
    if (!raw) return;
    let record;
    try {
      record = JSON.parse(raw);
    } catch {
      return;
    }
    if (!record || typeof record !== "object") return;
    if (record.sessionId !== sessionId) return;
    if (record.kind !== "elicitation" && record.kind !== "user_input") return;
    if (record.elicitationSource || (record.mode !== undefined && record.mode !== "form")) return;
    if (typeof record.requestId !== "string" || !record.requestId || record.requestId.length > 512) return;
    if (typeof record.toolCallId !== "string" || !openAskUsers.has(record.toolCallId)) return;
    const tool = openAskUsers.get(record.toolCallId);
    if (!tool || tool.elicitation_source || (tool.mode !== undefined && tool.mode !== "form")) return;
    // Select the newest request per tool first; resolved filtering happens after
    // selection so a resolved newer request cannot resurrect a superseded older one.
    const prev = bestByToolCall.get(record.toolCallId);
    if (!prev || mtime >= prev.mtime) {
      bestByToolCall.set(record.toolCallId, { record, mtime });
    }
  }

  async function scanDir(dir, depth) {
    if (visitedDirs.has(dir) || filesScanned >= MAX_JOURNAL_FILES || statsUsed >= MAX_JOURNAL_STATS) return;
    visitedDirs.add(dir);
    let entries;
    try {
      entries = await readdir(dir, { withFileTypes: true });
    } catch {
      return;
    }
    const subdirs = [];
    const files = [];
    let entriesInspected = 0;
    for (const entry of entries) {
      if (statsUsed >= MAX_JOURNAL_STATS || ++entriesInspected > MAX_JOURNAL_STATS) break;
      if (entry.isSymbolicLink()) continue;
      const full = join(dir, entry.name);
      if (entry.isDirectory()) {
        if (depth < 1 && subdirs.length < MAX_JOURNAL_SUBDIRS) {
          statsUsed++;
          try {
            const info = await lstat(full);
            if (info.isDirectory() && !info.isSymbolicLink()) {
              subdirs.push({ full, mtime: Number.isFinite(info.mtimeMs) ? info.mtimeMs : 0 });
            }
          } catch { /* ignore */ }
        }
      } else if (entry.isFile() && entry.name.endsWith(".json") && files.length < MAX_JOURNAL_FILES) {
        statsUsed++;
        try {
          const info = await lstat(full);
          if (info.isFile() && !info.isSymbolicLink() && info.size <= MAX_JOURNAL_FILE_BYTES) {
            files.push({ full, mtime: Number.isFinite(info.mtimeMs) ? info.mtimeMs : 0 });
          }
        } catch { /* ignore */ }
      }
    }
    files.sort((a, b) => b.mtime - a.mtime);
    subdirs.sort((a, b) => b.mtime - a.mtime);
    for (const file of files) {
      if (filesScanned >= MAX_JOURNAL_FILES) return;
      await inspectFile(file.full, file.mtime);
    }
    for (const sub of subdirs) {
      if (filesScanned >= MAX_JOURNAL_FILES || statsUsed >= MAX_JOURNAL_STATS) return;
      await scanDir(sub.full, depth + 1);
    }
  }

  // Probe exact open turn subdirectories first (O(1)) before bounded root scan.
  for (const tool of openAskUsers.values()) {
    if (tool.turn_id && safeSegment(tool.turn_id)) {
      await scanDir(join(journalRoot, tool.turn_id), 1);
    }
  }
  if (bestByToolCall.size < openAskUsers.size) {
    await scanDir(journalRoot, 0);
  }
  const recovered = [];
  const resolvedToolCalls = new Set();
  for (const [toolCallId, { record, mtime }] of bestByToolCall) {
    if (excludedRequestIds.has(record.requestId)) {
      resolvedToolCalls.add(toolCallId);
      continue;
    }
    const tool = openAskUsers.get(toolCallId);
    if (!tool) continue;
    recovered.push({
      family: record.kind,
      request_id: record.requestId,
      tool_call_id: toolCallId,
      message: tool.message,
      requested_schema: tool.requested_schema,
      choices: tool.choices,
      allow_freeform: tool.allow_freeform,
      answerable: true,
      reason: null,
      _mtime: mtime,
    });
  }
  return { recovered, resolvedToolCalls };
}

function normalizePersistedQuestion(entry) {
  if (!entry || typeof entry !== "object") return null;
  const family = entry.family;
  if (family !== "elicitation" && family !== "user_input") return null;
  if (typeof entry.request_id !== "string" || !entry.request_id || entry.request_id.length > 512) return null;
  if (entry.answerable !== true) return null;
  const toolCallId = typeof entry.tool_call_id === "string" && entry.tool_call_id.length <= 512
    ? entry.tool_call_id : null;
  return {
    family,
    request_id: entry.request_id,
    tool_call_id: toolCallId,
    message: String(entry.message ?? "").slice(0, 16000),
    requested_schema: entry.requested_schema && typeof entry.requested_schema === "object"
      ? entry.requested_schema : null,
    choices: Array.isArray(entry.choices) ? entry.choices.slice(0, 100) : null,
    allow_freeform: entry.allow_freeform !== false,
    answerable: true,
    reason: null,
  };
}

export class PendingQuestions {
  constructor({ stateRoot = undefined, onChange = null } = {}) {
    this._stateRoot = stateRoot;
    this._onChange = typeof onChange === "function" ? onChange : null;
    this._persistTimer = null;
    this._persisting = null;
    this._persistAgain = false;
    this.reset(null);
    this.acks = new Map();
    this.capability = null;
  }

  _resolveStateRoot() {
    if (this._stateRoot === null) return null;
    if (typeof this._stateRoot === "string") return this._stateRoot;
    return defaultStateRoot();
  }

  _sessionDir(sessionId = this.sessionId) {
    const root = this._resolveStateRoot();
    if (!root || !safeSegment(sessionId)) return null;
    return join(root, sessionId);
  }

  reset(sessionId) {
    if (this._persistTimer !== null) {
      clearTimeout(this._persistTimer);
      this._persistTimer = null;
    }
    this.sessionId = sessionId;
    this.generation = randomUUID();
    this.pending = new Map();
    this.tools = new Map();
    this.seen = new Set();
    this.resolved = [];
    this._closedTools = new Set();
    this._clearRevision = 0;
    this.lastEmptyPoll = null;
    this._hydratedSessionId = null;
    this._hydrating = null;
    this._persistAfterHydration = false;
  }

  _recordClosedTool(toolCallId) {
    if (typeof toolCallId !== "string" || !toolCallId) return;
    this._closedTools.add(toolCallId);
    if (this._closedTools.size > 512) {
      this._closedTools.delete(this._closedTools.values().next().value);
    }
  }

  remember(requestId) {
    this.seen.add(requestId);
    if (this.seen.size > 512) this.seen.delete(this.seen.values().next().value);
  }

  _markResolved(requestId) {
    if (typeof requestId !== "string" || !requestId) return;
    this.remember(requestId);
    const idx = this.resolved.indexOf(requestId);
    if (idx >= 0) this.resolved.splice(idx, 1);
    this.resolved.push(requestId);
    while (this.resolved.length > MAX_RESOLVED_IDS) this.resolved.shift();
  }

  _schedulePersist() {
    if (this._resolveStateRoot() === null || !safeSegment(this.sessionId)) return;
    // Wait until initial hydration loads the existing sidecar so early live
    // events cannot overwrite persisted pending/resolved records before merge.
    if (this._hydratedSessionId !== this.sessionId) {
      this._persistAfterHydration = true;
      return;
    }
    if (this._persistTimer !== null) return;
    const scheduledSid = this.sessionId;
    this._persistTimer = setTimeout(() => {
      this._persistTimer = null;
      if (this.sessionId !== scheduledSid || this._hydratedSessionId !== scheduledSid) return;
      this.persist().catch(() => {});
    }, 0);
    this._persistTimer.unref?.();
  }

  async persist() {
    if (this._persisting) {
      this._persistAgain = true;
      return this._persisting;
    }
    const run = (async () => {
      do {
        this._persistAgain = false;
        // Capture and serialize the session snapshot synchronously before any
        // await so a rollover mid-I/O cannot cross-write another session's data.
        const sid = this.sessionId;
        const dir = this._sessionDir(sid);
        if (!dir) return;
        const answerable = [...this.pending.values()].filter((q) => q.answerable);
        const resolvedIds = [...this.resolved];
        const isEmpty = answerable.length === 0 && resolvedIds.length === 0;
        if (isEmpty && this._hydratedSessionId !== sid) return;
        const payload = isEmpty ? null : JSON.stringify({
          schema_version: PENDING_QUESTIONS_SCHEMA_VERSION,
          session_id: sid,
          updated_at: Date.now() / 1000,
          requests: answerable,
          resolved_request_ids: resolvedIds,
        });
        let dirInfo;
        try {
          dirInfo = await lstat(dir);
          if (!dirInfo.isDirectory() || dirInfo.isSymbolicLink()) return;
        } catch {
          return;
        }
        const sidecar = join(dir, PENDING_QUESTIONS_SIDECAR);
        if (isEmpty) {
          await unlink(sidecar).catch(() => {});
          continue;
        }
        const tmp = join(dir, `${PENDING_QUESTIONS_SIDECAR}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`);
        try {
          await writeFile(tmp, payload, { encoding: "utf-8", mode: 0o600 });
          await rename(tmp, sidecar);
        } catch {
          await unlink(tmp).catch(() => {});
        }
      } while (this._persistAgain);
    })().finally(() => {
      this._persisting = null;
    });
    this._persisting = run;
    return run;
  }

  async ensureHydrated(sessionId) {
    if (!sessionId) return;
    if (this.sessionId !== sessionId) this.reset(sessionId);
    if (this._hydratedSessionId === sessionId) return;
    if (this._hydrating && this._hydrating.sessionId === sessionId) {
      await this._hydrating.promise;
      return;
    }
    const promise = this._hydrate(sessionId).finally(() => {
      if (this._hydrating?.promise === promise) this._hydrating = null;
    });
    this._hydrating = { sessionId, promise };
    await promise;
  }

  async _hydrate(sessionId) {
    const startClearRevision = this._clearRevision;
    const dir = this._sessionDir(sessionId);
    if (!dir) {
      if (this.sessionId === sessionId) this._hydratedSessionId = sessionId;
      return;
    }
    try {
      const dirInfo = await lstat(dir);
      if (!dirInfo.isDirectory() || dirInfo.isSymbolicLink()) {
        if (this.sessionId === sessionId) this._hydratedSessionId = sessionId;
        return;
      }
    } catch {
      if (this.sessionId === sessionId) this._hydratedSessionId = sessionId;
      return;
    }
    const transcript = await readTranscriptRecoveryState(dir);
    const sidecarRaw = await readBoundedFile(join(dir, PENDING_QUESTIONS_SIDECAR), PENDING_QUESTIONS_MAX_BYTES);
    let sidecar = null;
    if (sidecarRaw) {
      try {
        const parsed = JSON.parse(sidecarRaw);
        if (parsed && typeof parsed === "object"
          && parsed.schema_version === PENDING_QUESTIONS_SCHEMA_VERSION
          && parsed.session_id === sessionId) {
          sidecar = parsed;
        }
      } catch {
        sidecar = null;
      }
    }
    if (this.sessionId !== sessionId) return;
    if (this._clearRevision !== startClearRevision) {
      this._hydratedSessionId = sessionId;
      return;
    }
    const excludedRequestIds = new Set(this.seen);
    if (transcript) {
      for (const id of transcript.recordedRequestIds) {
        excludedRequestIds.add(id);
        this.remember(id);
      }
    }
    if (Array.isArray(sidecar?.resolved_request_ids)) {
      for (const id of sidecar.resolved_request_ids.slice(-MAX_RESOLVED_IDS)) {
        if (typeof id === "string" && id && id.length <= 512) {
          excludedRequestIds.add(id);
          this._markResolved(id);
        }
      }
    }
    let mutated = false;
    const liveToolCalls = new Set(
      [...this.pending.values()].map((q) => q.tool_call_id).filter(Boolean),
    );
    const sidecarByToolCall = new Map();
    const sidecarWithoutTool = [];
    const uncertainTruncatedToolCalls = new Set();
    const uncertainTruncatedRequests = new Set();
    if (Array.isArray(sidecar?.requests)) {
      for (const rawEntry of sidecar.requests.slice(0, 32)) {
        const q = normalizePersistedQuestion(rawEntry);
        if (!q) {
          mutated = true;
          continue;
        }
        if (excludedRequestIds.has(q.request_id) || this.pending.has(q.request_id)
          || (q.tool_call_id && this._closedTools.has(q.tool_call_id))) {
          mutated = true;
          continue;
        }
        if (transcript) {
          const explicitlyClosed = (q.tool_call_id && transcript.completedToolCallIds.has(q.tool_call_id))
            || transcript.recordedRequestIds.has(q.request_id);
          const clearedWithoutReopen = transcript.sawSessionClear
            && !(q.tool_call_id && transcript.openAskUsers.has(q.tool_call_id));
          const missingFromCompleteTranscript = !transcript.truncated
            && (!q.tool_call_id || !transcript.openAskUsers.has(q.tool_call_id));
          if (explicitlyClosed || clearedWithoutReopen || missingFromCompleteTranscript) {
            mutated = true;
            continue;
          }
          if (transcript.truncated && q.tool_call_id && !transcript.openAskUsers.has(q.tool_call_id)) {
            uncertainTruncatedToolCalls.add(q.tool_call_id);
            uncertainTruncatedRequests.add(q.request_id);
          }
        }
        if (q.tool_call_id && liveToolCalls.has(q.tool_call_id)) continue;
        if (q.tool_call_id) sidecarByToolCall.set(q.tool_call_id, q);
        else sidecarWithoutTool.push(q);
      }
    }
    if (uncertainTruncatedToolCalls.size > 0) {
      const scan = await verifyTargetsInFullTranscript(
        dir, uncertainTruncatedToolCalls, uncertainTruncatedRequests,
      );
      if (this.sessionId !== sessionId) return;
      if (this._clearRevision !== startClearRevision) {
        this._hydratedSessionId = sessionId;
        return;
      }
      for (const toolCallId of uncertainTruncatedToolCalls) {
        if (!scan.verified) {
          // Do not advertise unverified requests, and do not erase their
          // durable sidecar record solely due to the scan size bound.
          sidecarByToolCall.delete(toolCallId);
        } else if (!scan.openToolCallIds.has(toolCallId)) {
          sidecarByToolCall.delete(toolCallId);
          mutated = true;
        }
      }
    }
    // Check structured journal for all still-open root ask_user calls so a
    // superseding native request recorded while the extension was down replaces
    // an obsolete sidecar entry for the same tool_call_id, and a resolved newest
    // request suppresses older superseded entries for that tool.
    const journalByToolCall = new Map();
    const resolvedJournalTools = new Set();
    if (transcript && transcript.openAskUsers.size > 0) {
      const openForJournal = new Map();
      for (const [toolCallId, info] of transcript.openAskUsers) {
        if (!liveToolCalls.has(toolCallId) && !this._closedTools.has(toolCallId)) {
          openForJournal.set(toolCallId, info);
        }
      }
      if (openForJournal.size > 0) {
        const { recovered: fromJournal, resolvedToolCalls } = await readJournalRequests(
          dir, sessionId, openForJournal, excludedRequestIds,
        );
        if (this.sessionId !== sessionId) return;
        if (this._clearRevision !== startClearRevision) {
          this._hydratedSessionId = sessionId;
          return;
        }
        for (const tid of resolvedToolCalls) resolvedJournalTools.add(tid);
        for (const q of fromJournal) {
          if (this.seen.has(q.request_id) || this.pending.has(q.request_id)) continue;
          if (q.tool_call_id && this._closedTools.has(q.tool_call_id)) continue;
          const { _mtime, ...clean } = q;
          journalByToolCall.set(clean.tool_call_id, { question: clean, mtime: _mtime ?? 0 });
        }
      }
    }
    const sidecarUpdatedAtMs = Number.isFinite(sidecar?.updated_at) ? sidecar.updated_at * 1000 : 0;
    const toInstall = [...sidecarWithoutTool];
    const allToolIds = new Set([...sidecarByToolCall.keys(), ...journalByToolCall.keys()]);
    for (const toolCallId of allToolIds) {
      if (this._closedTools.has(toolCallId)) continue;
      if (resolvedJournalTools.has(toolCallId)) {
        const obsolete = sidecarByToolCall.get(toolCallId);
        if (obsolete) {
          this._markResolved(obsolete.request_id);
          mutated = true;
        }
        continue;
      }
      if ([...this.pending.values()].some((p) => p.tool_call_id === toolCallId)) continue;
      const fromSidecar = sidecarByToolCall.get(toolCallId);
      const fromJournal = journalByToolCall.get(toolCallId);
      if (fromSidecar && fromJournal && fromJournal.question.request_id !== fromSidecar.request_id
        && fromJournal.mtime >= sidecarUpdatedAtMs) {
        this._markResolved(fromSidecar.request_id);
        toInstall.push(fromJournal.question);
        mutated = true;
      } else if (fromSidecar) {
        toInstall.push(fromSidecar);
      } else if (fromJournal) {
        toInstall.push(fromJournal.question);
        mutated = true;
      }
    }
    for (const q of toInstall) {
      if (this.seen.has(q.request_id) || this.pending.has(q.request_id)) continue;
      if (q.tool_call_id && (this._closedTools.has(q.tool_call_id)
        || [...this.pending.values()].some((p) => p.tool_call_id === q.tool_call_id))) continue;
      this.remember(q.request_id);
      this.pending.set(q.request_id, q);
      if (q.tool_call_id && !this._closedTools.has(q.tool_call_id)) {
        this.tools.set(q.tool_call_id, "ask_user");
        if (this.tools.size > 128) this.tools.delete(this.tools.keys().next().value);
      }
    }
    while (this.pending.size > 32) this.pending.delete(this.pending.keys().next().value);
    this._hydratedSessionId = sessionId;
    const shouldPersist = mutated || this._persistAfterHydration;
    this._persistAfterHydration = false;
    if (shouldPersist) {
      this.lastEmptyPoll = null;
      await this.persist();
    }
  }

  observe(event, sessionId) {
    if (sessionId !== this.sessionId) this.reset(sessionId);
    if (!sessionId || isSubAgentEvent(event)) return;
    const data = event?.data || {};
    let changed = false;
    if (event.type === "tool.execution_start") {
      this.tools.set(data.toolCallId, data.toolName);
      if (this.tools.size > 128) this.tools.delete(this.tools.keys().next().value);
    }
    if (["abort", "session.idle", "assistant.idle"].includes(event.type)) {
      this._clearRevision++;
      if (this.pending.size > 0) {
        for (const id of this.pending.keys()) this._markResolved(id);
        this.pending.clear();
        changed = true;
      }
    }
    if (event.type === "tool.execution_complete") {
      this.tools.delete(data.toolCallId);
      this._recordClosedTool(data.toolCallId);
      for (const [id, question] of this.pending) {
        if (question.tool_call_id === data.toolCallId) {
          this.pending.delete(id);
          this._markResolved(id);
          changed = true;
        }
      }
    }
    if (QUESTION_TYPES.includes(event.type) && typeof data.requestId === "string"
      && data.requestId && data.requestId.length <= 512) {
      if (event.type.endsWith(".completed")) {
        if (this.pending.delete(data.requestId)) changed = true;
        this._markResolved(data.requestId);
      } else if (!this.seen.has(data.requestId)) {
        this.remember(data.requestId);
        const family = event.type.split(".")[0];
        const agentQuestion = this.tools.get(data.toolCallId) === "ask_user"
          && !data.elicitationSource && (data.mode === undefined || data.mode === "form");
        for (const [id, question] of this.pending) {
          if (data.toolCallId && question.tool_call_id === data.toolCallId) {
            this.pending.delete(id);
            this._markResolved(id);
          }
        }
        this.pending.set(data.requestId, {
          family, request_id: data.requestId, tool_call_id: data.toolCallId || null,
          message: String(data.message ?? data.question ?? "").slice(0, 16000),
          requested_schema: data.requestedSchema || null,
          choices: data.choices || null, allow_freeform: data.allowFreeform !== false,
          answerable: agentQuestion,
          reason: agentQuestion ? null : "only agent-initiated ask_user questions are answerable",
        });
        if (this.pending.size > 32) this.pending.delete(this.pending.keys().next().value);
        changed = true;
      }
    }
    if (changed) {
      this.lastEmptyPoll = null;
      this._schedulePersist();
      this._onChange?.(sessionId);
    }
  }

  snapshot(session, identity) {
    return {
      ...identity, generation: this.generation,
      requests: [...this.pending.values()].map((question) => {
        const supported = typeof session.rpc?.ui?.[METHODS[question.family]] === "function";
        return {
          ...question, answerable: question.answerable && supported,
          reason: supported ? question.reason : "SDK pending-question operation is unavailable",
        };
      }),
    };
  }

  async apply(control, session, { isCurrent = () => true, now = Date.now } = {}) {
    const body = control?.body;
    const ack = (state, detail) => ({
      generation: body?.generation || "", request_id: body?.request_id || "", state, detail,
    });
    if (!body || body.session_id !== this.sessionId || body.generation !== this.generation
      || !isCurrent() || !Number.isFinite(body.expires_at) || now() / 1000 >= body.expires_at) {
      return ack("rejected", "native session, generation or answer deadline changed");
    }
    const question = this.pending.get(body.request_id);
    const method = METHODS[body.family];
    if (!question?.answerable || question.family !== body.family
      || typeof session.rpc?.ui?.[method] !== "function") {
      return ack("rejected", "the exact answerable native question is no longer pending");
    }
    const content = body.content;
    if (!content || typeof content !== "object" || Array.isArray(content)
      || !["accept", "decline", "cancel"].includes(body.action)) {
      return ack("rejected", "invalid question response");
    }
    let response;
    if (body.family === "user_input") {
      if (body.action !== "accept" || Object.keys(content).length !== 1
        || typeof content.answer !== "string"
        || (!question.allow_freeform && !question.choices?.includes(content.answer))) {
        return ack("rejected", "user_input requires an allowed text answer");
      }
      response = {
        requestId: body.request_id,
        response: { answer: content.answer, wasFreeform: !question.choices?.includes(content.answer) },
      };
    } else {
      response = { requestId: body.request_id, result: { action: body.action, content } };
    }
    // Reserve before yielding and persist resolution before RPC so neither a
    // duplicate control nor an extension crash mid-RPC can resurrect the request.
    // If a pre-RPC check rejects before the SDK call, restore the still-open
    // question so the open native form remains recoverable.
    const applyClearRevision = this._clearRevision;
    this.pending.delete(body.request_id);
    this._markResolved(body.request_id);
    await this.persist().catch(() => {});
    if (body.session_id !== this.sessionId || body.generation !== this.generation
      || !isCurrent() || now() / 1000 >= body.expires_at) {
      const stillOpen = body.session_id === this.sessionId
        && body.generation === this.generation
        && this._clearRevision === applyClearRevision
        && !(question.tool_call_id && this._closedTools.has(question.tool_call_id))
        && !this.pending.has(body.request_id);
      if (stillOpen) {
        const idx = this.resolved.indexOf(body.request_id);
        if (idx >= 0) this.resolved.splice(idx, 1);
        this.pending.set(body.request_id, question);
        await this.persist().catch(() => {});
      }
      return ack("rejected", "native session, generation or answer deadline changed");
    }
    try {
      const result = await session.rpc.ui[method](response);
      const outcome = result?.success === true
        ? ack("accepted", "native pending-question RPC accepted the response")
        : result?.success === false
          ? ack("rejected", "native request was already answered, cancelled or superseded")
          : ack("unknown", "native RPC returned no acceptance result");
      if (outcome.state === "accepted") {
        try {
          await session.log?.(
            `agent-bridge question answer accepted: ${body.family} ${body.request_id}; ` +
            `sender=${String(control.sender || "unknown").replace(/[\r\n]/g, " ").slice(0, 512)}`,
          );
        } catch { /* the durable control outcome remains authoritative */ }
      }
      return outcome;
    } catch {
      return ack("unknown", "native answer outcome is unknown; inspect the terminal, do not replay");
    }
  }
}

export const QUESTION_CAPABILITY_RECHECK_MS = 30_000;
// Keep below the daemon's 15s empty-observation freshness TTL (live_questions.py).
export const QUESTION_IDLE_POLL_MS = 10_000;

export async function pollQuestions(sid, {
  questions, identity, session, request, isCurrent = () => true,
  endpointKey = () => "", now = Date.now, log = () => {},
  getHealth = null,
  idlePollMs = QUESTION_IDLE_POLL_MS,
}) {
  if (!isCurrent()) return;
  await questions.ensureHydrated(sid);
  if (!isCurrent() || questions.sessionId !== sid) return;
  const key = endpointKey();
  if (!questions.capability || questions.capability.key !== key
    || now() - questions.capability.checkedAt >= QUESTION_CAPABILITY_RECHECK_MS) {
    const health = getHealth ? await getHealth() : await request("GET", "/health");
    if (!health || typeof health !== "object") return;
    questions.capability = {
      key: endpointKey(), checkedAt: now(),
      supported: health.capabilities?.live_question_answers === 1,
    };
  }
  if (!questions.capability.supported) return;
  if (questions.pending.size === 0 && questions.acks.size === 0
    && questions.lastEmptyPoll?.sid === sid
    && questions.lastEmptyPoll?.generation === questions.generation
    && questions.lastEmptyPoll?.key === key
    && now() - questions.lastEmptyPoll.at < idlePollMs) {
    return;
  }
  const base = `/api/v1/live-sessions/${encodeURIComponent(sid)}/questions`;
  for (const [id, entry] of questions.acks) {
    const original = `/api/v1/live-sessions/${encodeURIComponent(entry.sid)}/questions`;
    try {
      await request("POST", `${original}/answers/${id}/ack`, entry.ack);
    } catch (error) {
      if (![404, 409].includes(error?.status)) throw error;
      log(`question answer ${id}: original audit record unavailable; no native answer replay`);
    }
    questions.acks.delete(id);
  }
  const snapshot = questions.snapshot(session, identity);
  const sentEmpty = snapshot.requests.length === 0;
  if (!sentEmpty) questions.lastEmptyPoll = null;
  let result;
  try {
    result = await request("POST", `${base}/poll`, snapshot);
  } catch (error) {
    questions.lastEmptyPoll = null;
    if ([404, 409].includes(error?.status)) questions.capability = null;
    throw error;
  }
  const controls = result?.controls || [];
  if (sentEmpty && questions.pending.size === 0 && questions.acks.size === 0 && controls.length === 0) {
    questions.lastEmptyPoll = { sid, generation: questions.generation, key, at: now() };
  } else {
    questions.lastEmptyPoll = null;
  }
  for (const control of controls) {
    if (!Number.isSafeInteger(control?.id) || control.id <= 0) continue;
    const ack = await questions.apply(control, session, { isCurrent });
    questions.acks.set(control.id, { sid, ack });
    await request("POST", `${base}/answers/${control.id}/ack`, ack);
    questions.acks.delete(control.id);
  }
}
