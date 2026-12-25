import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  BYTES_PER_MB,
  createEventLogProbe,
  eventLogPath,
  formatEventLogStatus,
} from "../extensions/context-handoff/event-log-pressure.mjs";

test("status stays factual at every size, including former nudge thresholds", () => {
  for (const mb of [0, 50, 100, 536]) {
    const text = formatEventLogStatus(mb * BYTES_PER_MB);
    assert.ok(text.includes(`${mb.toFixed(1)} MB`));
    assert.match(text, /diagnostic only; no size-based rollover/);
    assert.doesNotMatch(text, /fresh session|threshold|handoff|checkpoint|save|trigger/i);
  }
  assert.match(formatEventLogStatus(null), /size unknown/);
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
