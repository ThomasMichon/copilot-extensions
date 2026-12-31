// Per-window operator-visible warning deduplicator.
//
// Enforces the standing transcript-hygiene boundary: each distinct warning
// condition is logged at most once per active window until explicitly reset
// (e.g., on recovery, compaction, or context clear). Never throws into caller
// event loops if the log sink is unavailable.

export function createWarningDeduplicator(logFn) {
  const emitted = new Set();

  return {
    warnOnce(key, message, options = { level: "warning" }) {
      const id = String(key);
      if (emitted.has(id)) return false;
      emitted.add(id);
      try {
        logFn(message, options);
      } catch {
        // A disconnected log sink must never abort extension lifecycle handling.
      }
      return true;
    },

    has(key) {
      return emitted.has(String(key));
    },

    clear(key) {
      if (key === undefined) {
        emitted.clear();
      } else {
        emitted.delete(String(key));
      }
    },
  };
}
