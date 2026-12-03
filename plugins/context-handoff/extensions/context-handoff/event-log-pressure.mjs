// Session event-log size pressure. The Copilot CLI appends every session
// event to <session-state>/<session-id>/events.jsonl and never rotates it;
// per-turn bookkeeping (notably turn_end on Windows) slows down as that file
// grows into the hundreds of MB. This signal is independent of token
// pressure: compaction or a context-only rollover that keeps the same session
// id does not shrink the log, so the only remedy is continuing in a fresh
// session. The plugin never deletes, rotates, or rewrites the log itself.
import { readFileSync, writeFileSync } from "node:fs";
import { stat } from "node:fs/promises";
import { join } from "node:path";

export const EVENT_LOG_FILE_NAME = "events.jsonl";
export const EVENT_LOG_SIDECAR_FILE_NAME = "context-handoff-event-log.json";
export const BYTES_PER_MB = 1024 * 1024;
export const ADVISORY_EVENT_LOG_MB = 50;
export const ROLLOVER_EVENT_LOG_MB = 100;
// Size only matters at MB granularity, so one stat() per minute is plenty and
// keeps per-usage-update evaluation effectively free.
export const DEFAULT_EVENT_LOG_STAT_INTERVAL_MS = 60_000;

export const DEFAULT_EVENT_LOG_THRESHOLDS = Object.freeze({
  advisoryMb: ADVISORY_EVENT_LOG_MB,
  rolloverMb: ROLLOVER_EVENT_LOG_MB,
});

const LEVEL_RANK = Object.freeze({ advisory: 1, rollover: 2 });

export function validateEventLogThresholds(thresholds, source = "event_log") {
  const merged = { ...DEFAULT_EVENT_LOG_THRESHOLDS, ...(thresholds ?? {}) };
  for (const [key, label] of [["advisoryMb", "advisory_mb"], ["rolloverMb", "rollover_mb"]]) {
    if (!Number.isInteger(merged[key]) || merged[key] < 1) {
      throw new Error(`${source}: ${label} must be a positive integer (MB)`);
    }
  }
  if (merged.advisoryMb >= merged.rolloverMb) {
    throw new Error(`${source}: advisory_mb must be less than rollover_mb`);
  }
  return Object.freeze({ advisoryMb: merged.advisoryMb, rolloverMb: merged.rolloverMb });
}

export function eventLogPath(sessionStateRoot, sessionId) {
  if (!sessionStateRoot || !sessionId) return null;
  return join(sessionStateRoot, sessionId, EVENT_LOG_FILE_NAME);
}

export function formatEventLogSize(sizeBytes) {
  return `${(sizeBytes / BYTES_PER_MB).toFixed(1)} MB`;
}

// Pure classification of a known size. A null/unknown size is never pressure.
export function eventLogPressure(sizeBytes, thresholds = DEFAULT_EVENT_LOG_THRESHOLDS) {
  const normalized = validateEventLogThresholds(thresholds);
  const known = Number.isFinite(sizeBytes) && sizeBytes >= 0;
  const advisory = known && sizeBytes >= normalized.advisoryMb * BYTES_PER_MB;
  const rollover = known && sizeBytes >= normalized.rolloverMb * BYTES_PER_MB;
  return {
    ...normalized,
    sizeBytes: known ? sizeBytes : null,
    advisory,
    rollover,
    level: rollover ? "rollover" : advisory ? "advisory" : null,
  };
}

export function eventLogLevelRank(level) {
  return LEVEL_RANK[level] ?? 0;
}

// Keep the larger size snapshot while a nudge waits for idle. Tiers computed
// under different configurations are not comparable, so compare sizes and let
// delivery reclassify against the thresholds then in force.
export function mergeQueuedEventLogNudge(pending, pressure) {
  if (!pressure?.level) return pending ?? null;
  if (!pending || !(pending.sizeBytes >= pressure.sizeBytes)) return pressure;
  return pending;
}

// Re-evaluate a nudge queued earlier against the thresholds in force at
// delivery, so a live config change between queueing and the idle boundary
// drops or downgrades it instead of announcing (and recording) a stale tier.
export function resolveQueuedEventLogNudge(pending, thresholds, notifiedLevel) {
  if (!pending?.level) return null;
  let current;
  try {
    current = eventLogPressure(pending.sizeBytes, thresholds);
  } catch {
    current = eventLogPressure(pending.sizeBytes);
  }
  if (eventLogLevelRank(current.level) <= eventLogLevelRank(notifiedLevel)) return null;
  return current;
}

export function eventLogRecommendation(pressure) {
  if (!pressure?.level) return null;
  const size = formatEventLogSize(pressure.sizeBytes);
  const why =
    "large logs slow per-turn bookkeeping (turn_end), most visibly on Windows. " +
    "Compaction or a context-only rollover that keeps this session id does not " +
    "shrink the log.";
  if (pressure.level === "rollover") {
    return (
      `This session's event log (events.jsonl) is ${size}, past the ` +
      `${pressure.rolloverMb} MB rollover threshold; ${why} At the next clean ` +
      "boundary, continue in a fresh session: use the context-handoff skill to " +
      "save and trigger a handoff (or start a new session and resume from a " +
      "checkpoint). Do not delete or edit events.jsonl."
    );
  }
  return (
    `This session's event log (events.jsonl) is ${size}, past the ` +
    `${pressure.advisoryMb} MB advisory threshold; ${why} Plan to continue in a ` +
    `fresh session before it reaches ${pressure.rolloverMb} MB.`
  );
}

// Throttled, fail-open size probe: at most one stat() per path per interval,
// never reads the file, and reports null when the session folder or file is
// unknown, missing, or unreadable.
export function createEventLogProbe({
  intervalMs = DEFAULT_EVENT_LOG_STAT_INTERVAL_MS,
  now = () => Date.now(),
  statFn = stat,
} = {}) {
  let cached = null;  // { path, at, sizeBytes }
  let inFlight = null;  // { path, promise } -- concurrent callers share one stat()
  return {
    async size(path, { fresh = false } = {}) {
      if (!path) return null;
      const at = now();
      if (!fresh && cached && cached.path === path && at - cached.at < intervalMs) {
        return cached.sizeBytes;
      }
      if (inFlight && inFlight.path === path) return inFlight.promise;
      const promise = (async () => {
        let sizeBytes = null;
        try {
          const info = await statFn(path);
          sizeBytes = info.isFile() ? info.size : null;
        } catch {
          sizeBytes = null;
        }
        cached = { path, at, sizeBytes };
        return sizeBytes;
      })();
      const entry = { path, promise };
      inFlight = entry;
      try {
        return await promise;
      } finally {
        if (inFlight === entry) inFlight = null;
      }
    },
  };
}

// The highest tier already announced for this session, kept in a sidecar so a
// module reload/reconnect does not re-announce it. Best-effort both ways.
export function readNotifiedEventLogLevel(sidecarPath) {
  try {
    const level = JSON.parse(readFileSync(sidecarPath, "utf-8"))?.notifiedLevel;
    return Object.hasOwn(LEVEL_RANK, level) ? level : null;
  } catch {
    return null;
  }
}

export function writeNotifiedEventLogLevel(sidecarPath, level, sizeBytes) {
  try {
    writeFileSync(
      sidecarPath,
      JSON.stringify({ notifiedLevel: level, sizeBytes, updatedAt: new Date().toISOString() }),
      "utf-8",
    );
    return true;
  } catch {
    return false;
  }
}
