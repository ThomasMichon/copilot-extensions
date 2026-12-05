// Read-only diagnostics for explicit pressure-status requests, never a
// trigger for automatic prompts or session rollover.
import { stat } from "node:fs/promises";
import { join } from "node:path";

export const EVENT_LOG_FILE_NAME = "events.jsonl";
export const BYTES_PER_MB = 1024 * 1024;
export const ADVISORY_EVENT_LOG_MB = 50;
export const ROLLOVER_EVENT_LOG_MB = 100;
export const DEFAULT_EVENT_LOG_STAT_INTERVAL_MS = 60_000;

// Accepted for configuration compatibility; these no longer control behavior.
export const DEFAULT_EVENT_LOG_THRESHOLDS = Object.freeze({
  advisoryMb: ADVISORY_EVENT_LOG_MB,
  rolloverMb: ROLLOVER_EVENT_LOG_MB,
});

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

export function formatEventLogStatus(sizeBytes) {
  const size = Number.isFinite(sizeBytes) && sizeBytes >= 0
    ? formatEventLogSize(sizeBytes) : "size unknown";
  return `- Session event log: ${size} (diagnostic only; no size-based rollover).`;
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
