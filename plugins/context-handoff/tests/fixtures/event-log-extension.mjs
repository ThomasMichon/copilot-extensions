import assert from "node:assert/strict";
import { access, mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

await import(pathToFileURL(process.argv[2]).href);
const session = globalThis.nativeTestSession;
const tools = session.config.tools.definitions ?? session.config.tools;
const status = tools.find((tool) => tool.name === "handoff_pressure");
const onPermissionRequest = session.config.permissions?.onRequest ?? session.config.onPermissionRequest;
const emit = async (type, data = {}) => session.handlers.get(type)?.({ data });
const sessionId = "fixture-event-log";
const root = join(process.env.COPILOT_HOME || join(process.env.HOME, ".copilot"), "session-state", sessionId);
await mkdir(root, { recursive: true });
const path = join(root, "events.jsonl");
const sidecar = join(root, "context-handoff-event-log.json");
const usage = { currentTokens: 100, tokenLimit: 1000, messagesLength: 8 };
const unknown = await status.handler({ action: "status" }, { sessionId });
assert.match(unknown, /Session event log: size unknown/);

for (const mb of [1, 2]) {
  const contents = "x".repeat(mb * 1024 * 1024);
  await writeFile(path, contents);
  // Explicit status refreshes the probe, including its legacy throttled cache.
  const text = await status.handler({ action: "status" }, {});
  await emit("session.usage_info", usage);
  await emit("session.idle");
  assert.equal(session.prompts.length, 0, `${mb} MB must not cause an automatic prompt`);
  assert.doesNotMatch(session.logs.join("\n"), /event log|events\.jsonl/);
  assert.ok(text.includes(`Session event log: ${mb.toFixed(1)} MB (diagnostic only`));
  assert.doesNotMatch(text, /fresh session|rollover threshold|advisory threshold|save.*trigger/i);
  assert.equal(await readFile(path, "utf8"), contents);
  await assert.rejects(access(sidecar), { code: "ENOENT" });
}

await emit("session.usage_info", { ...usage, currentTokens: 710 });
await emit("session.idle");
assert.equal(session.prompts.length, 1);
assert.match(session.prompts[0], /Context Handoff -- native/);
assert.doesNotMatch(session.prompts[0], /events\.jsonl/);
assert.equal((await onPermissionRequest({ kind: "write" })).kind, "approve");
