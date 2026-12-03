import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  BYTES_PER_MB,
  createEventLogProbe,
  eventLogPath,
  eventLogPressure,
  eventLogRecommendation,
  mergeQueuedEventLogNudge,
  readNotifiedEventLogLevel,
  resolveQueuedEventLogNudge,
  writeNotifiedEventLogLevel,
} from "../extensions/context-handoff/event-log-pressure.mjs";

test("classifies event-log size against default 50/100 MB thresholds", () => {
  assert.equal(eventLogPressure(49 * BYTES_PER_MB).level, null);
  assert.equal(eventLogPressure(50 * BYTES_PER_MB).level, "advisory");
  assert.equal(eventLogPressure(100 * BYTES_PER_MB - 1).level, "advisory");
  const rollover = eventLogPressure(536 * BYTES_PER_MB);
  assert.equal(rollover.level, "rollover");
  assert.equal(rollover.advisory, true);
  const text = eventLogRecommendation(rollover);
  assert.match(text, /events\.jsonl\) is 536\.0 MB/);
  assert.match(text, /fresh session/);
  assert.match(text, /Do not delete or edit events\.jsonl/);
  assert.match(eventLogRecommendation(eventLogPressure(60 * BYTES_PER_MB)), /before it reaches 100 MB/);
});

test("configured thresholds override the defaults and unknown sizes are never pressure", () => {
  const thresholds = { advisoryMb: 5, rolloverMb: 10 };
  assert.equal(eventLogPressure(6 * BYTES_PER_MB, thresholds).level, "advisory");
  assert.equal(eventLogPressure(10 * BYTES_PER_MB, thresholds).level, "rollover");
  assert.equal(eventLogPressure(null).level, null);
  assert.equal(eventLogRecommendation(eventLogPressure(null)), null);
  assert.throws(() => eventLogPressure(1, { advisoryMb: 10, rolloverMb: 10 }), /advisory_mb must be less/);
});

test("probe stats at most once per interval and fails open on a missing file or session", async () => {
  const root = mkdtempSync(join(tmpdir(), "context-handoff-events-"));
  try {
    assert.equal(eventLogPath(root, null), null);
    let clock = 0;
    let stats = 0;
    const probe = createEventLogProbe({
      intervalMs: 1000,
      now: () => clock,
      statFn: async (path) => {
        stats++;
        const { stat } = await import("node:fs/promises");
        return stat(path);
      },
    });
    assert.equal(await probe.size(null), null);
    assert.equal(stats, 0);
    const path = eventLogPath(root, "sid");
    assert.equal(await probe.size(path), null);  // session folder missing
    writeFileSync(join(root, "events.jsonl"), "x".repeat(10));
    const direct = join(root, "events.jsonl");
    assert.equal(await probe.size(direct), 10);
    writeFileSync(direct, "x".repeat(20));
    assert.equal(await probe.size(direct), 10);  // cached within the interval
    assert.equal(await probe.size(direct, { fresh: true }), 20);
    clock = 5000;
    writeFileSync(direct, "x".repeat(30));
    assert.equal(await probe.size(direct), 30);
    assert.equal(stats, 4);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("notified tier sidecar round-trips and tolerates missing or corrupt files", () => {
  const root = mkdtempSync(join(tmpdir(), "context-handoff-events-"));
  try {
    const sidecar = join(root, "context-handoff-event-log.json");
    assert.equal(readNotifiedEventLogLevel(sidecar), null);
    assert.equal(writeNotifiedEventLogLevel(sidecar, "advisory", 1), true);
    assert.equal(readNotifiedEventLogLevel(sidecar), "advisory");
    writeFileSync(sidecar, "{not json");
    assert.equal(readNotifiedEventLogLevel(sidecar), null);
    assert.equal(writeNotifiedEventLogLevel(join(root, "missing", "x.json"), "rollover", 1), false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("a queued nudge is reclassified against thresholds changed before delivery", () => {
  const queued = eventLogPressure(120 * BYTES_PER_MB);
  assert.equal(queued.level, "rollover");
  assert.equal(resolveQueuedEventLogNudge(queued, { advisoryMb: 200, rolloverMb: 300 }, null), null);
  const downgraded = resolveQueuedEventLogNudge(queued, { advisoryMb: 100, rolloverMb: 300 }, null);
  assert.equal(downgraded.level, "advisory");
  assert.match(eventLogRecommendation(downgraded), /100 MB advisory threshold/);
  assert.equal(resolveQueuedEventLogNudge(queued, { advisoryMb: 100, rolloverMb: 300 }, "advisory"), null);
  assert.equal(resolveQueuedEventLogNudge(queued, { advisoryMb: 50, rolloverMb: 100 }, "advisory").level, "rollover");
  assert.equal(resolveQueuedEventLogNudge(null, undefined, null), null);
});

test("a threshold reload plus log growth keeps the newer, larger snapshot", () => {
  const raised = { advisoryMb: 200, rolloverMb: 300 };
  let pending = mergeQueuedEventLogNudge(null, eventLogPressure(120 * BYTES_PER_MB));
  pending = mergeQueuedEventLogNudge(pending, eventLogPressure(250 * BYTES_PER_MB, raised));
  assert.equal(pending.sizeBytes, 250 * BYTES_PER_MB);
  assert.equal(resolveQueuedEventLogNudge(pending, raised, null).level, "advisory");
  assert.equal(mergeQueuedEventLogNudge(pending, eventLogPressure(10 * BYTES_PER_MB)), pending);
});

test("concurrent probes on a cold cache share a single stat()", async () => {
  let calls = 0;
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const probe = createEventLogProbe({
    statFn: async () => { calls += 1; await gate; return { isFile: () => true, size: 7 }; },
  });
  const pending = [probe.size("/x/events.jsonl"), probe.size("/x/events.jsonl")];
  release();
  assert.deepEqual(await Promise.all(pending), [7, 7]);
  assert.equal(calls, 1);
});
