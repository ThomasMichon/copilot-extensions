import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  PENDING_QUESTIONS_SIDECAR,
  PendingQuestions,
  pollQuestions,
} from "../../../libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/questions.mjs";

function fixture(family = "elicitation", extra = {}) {
  const questions = new PendingQuestions();
  questions.observe({
    type: "tool.execution_start", data: { toolCallId: "tool-1", toolName: "ask_user" },
  }, "native-1");
  questions.observe({
    type: `${family}.requested`,
    data: { requestId: "question-1", toolCallId: "tool-1", message: "Choose",
      question: "Choose", ...extra },
  }, "native-1");
  const calls = [];
  const session = {
    rpc: { ui: {
      handlePendingElicitation: async (body) => { calls.push(body); return { success: true }; },
      handlePendingUserInput: async (body) => { calls.push(body); return { success: true }; },
    } },
    log: async () => {},
  };
  const control = {
    id: 1, sender: "delegated-controller",
    body: {
      session_id: "native-1", generation: questions.generation, request_id: "question-1",
      family, action: "accept", content: family === "user_input" ? { answer: "blue" } : { color: "blue" },
      expires_at: Date.now() / 1000 + 30,
    },
  };
  return { questions, session, control, calls };
}

for (const family of ["elicitation", "user_input"]) {
  test(`answers ${family} through its exact ordinary pending RPC once`, async () => {
    const f = fixture(family);
    const outcomes = await Promise.all([
      f.questions.apply(f.control, f.session), f.questions.apply(f.control, f.session),
    ]);
    assert.deepEqual(outcomes.map((item) => item.state), ["accepted", "rejected"]);
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].requestId, "question-1");
    if (family === "elicitation") {
      assert.deepEqual(f.calls[0].result, { action: "accept", content: { color: "blue" } });
    } else {
      assert.deepEqual(f.calls[0].response, { answer: "blue", wasFreeform: true });
    }
    assert.equal(f.questions.snapshot(f.session, {}).requests.length, 0);
  });
}

test("native terminal wins without turning a false SDK result into success", async () => {
  const f = fixture();
  f.session.rpc.ui.handlePendingElicitation = async () => ({ success: false });
  assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
});

test("a timeline-log failure does not hide an already accepted native answer", async () => {
  const f = fixture();
  f.session.log = () => { throw new Error("timeline unavailable"); };
  assert.equal((await f.questions.apply(f.control, f.session)).state, "accepted");
  assert.equal(f.calls.length, 1);
});

test("completed, superseded and redelivered questions do not reopen", async () => {
  const f = fixture();
  f.questions.observe({ type: "elicitation.completed", data: { requestId: "question-1" } }, "native-1");
  f.questions.observe({
    type: "elicitation.requested",
    data: { requestId: "question-1", toolCallId: "tool-1", message: "Choose" },
  }, "native-1");
  assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
  f.questions.observe({
    type: "elicitation.requested",
    data: { requestId: "question-2", toolCallId: "tool-1", message: "Choose" },
  }, "native-1");
  assert.deepEqual([...f.questions.pending.keys()], ["question-2"]);
  assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
  assert.equal(f.calls.length, 0);
});

test("session, generation, request, deadline and current-owner mismatches refuse before RPC", async () => {
  for (const mismatch of [
    { session_id: "native-2" }, { generation: "old-generation" },
    { request_id: "question-2" }, { expires_at: 0 }, { family: "permission" },
  ]) {
    const f = fixture();
    Object.assign(f.control.body, mismatch);
    assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
    assert.equal(f.calls.length, 0);
  }
  const f = fixture();
  assert.equal((await f.questions.apply(f.control, f.session, { isCurrent: () => false })).state, "rejected");
  f.questions.observe({ type: "session.start", data: {} }, "native-2");
  assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
  assert.equal(f.calls.length, 0);
});

test("permission, sourced MCP, URL and nested questions are never answerable", async () => {
  for (const extra of [{ elicitationSource: "example-server" }, { mode: "url" }]) {
    const f = fixture("elicitation", extra);
    assert.equal(f.questions.snapshot(f.session, {}).requests[0].answerable, false);
    assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
    assert.equal(f.calls.length, 0);
  }
  const f = fixture();
  f.questions.reset("native-1");
  for (const type of ["permission.requested", "exit_plan_mode.requested", "auto_mode_switch.requested"]) {
    f.questions.observe({ type, data: { requestId: "question-1" } }, "native-1");
  }
  f.questions.observe({
    type: "elicitation.requested", agentId: "child",
    data: { requestId: "question-1", toolCallId: "tool-1" },
  }, "native-1");
  assert.equal(f.questions.pending.size, 0);
});

test("unsupported SDK and malformed user input refuse; unknown RPC effects never retry", async () => {
  const f = fixture("user_input", { choices: ["red"], allowFreeform: false });
  assert.equal((await f.questions.apply(f.control, f.session)).state, "rejected");
  delete f.session.rpc.ui.handlePendingUserInput;
  assert.equal(f.questions.snapshot(f.session, {}).requests[0].answerable, false);
  const other = fixture();
  other.session.rpc.ui.handlePendingElicitation = async () => { throw new Error("transport lost"); };
  assert.equal((await other.questions.apply(other.control, other.session)).state, "unknown");
  assert.equal((await other.questions.apply(other.control, other.session)).state, "rejected");
});

test("question poll gates the running provider and retries acknowledgments, not answers", async () => {
  const f = fixture();
  let permitted = false;
  let failAck = true;
  let polls = 0;
  let time = Date.now();
  const requests = [];
  const request = async (method, path, body) => {
    requests.push({ method, path, body });
    if (path === "/health") return { capabilities: permitted ? { live_question_answers: 1 } : {} };
    if (path.endsWith("/poll")) {
      polls++;
      return { controls: polls === 1 ? [f.control] : [] };
    }
    if (failAck) { failAck = false; throw new Error("ACK transport lost"); }
    return { acked: 1 };
  };
  const options = { ...f, identity: { pid: 123, process_started_at: 1 }, request, now: () => time };
  await pollQuestions("native-1", options);
  assert.equal(polls, 0);
  permitted = true;
  time += 30_000;
  await assert.rejects(pollQuestions("native-1", options), /ACK transport lost/);
  assert.equal(f.calls.length, 1);
  await pollQuestions("native-1", options);
  assert.equal(f.calls.length, 1);
  assert.equal(f.questions.acks.size, 0);
  assert.equal(requests.filter((r) => r.path.endsWith("/ack")).length, 2);
});

test("rollover retries a known native outcome under its original audit scope", async () => {
  const f = fixture();
  const originalAck = { generation: f.questions.generation, request_id: "question-1", state: "accepted" };
  f.questions.acks.set(1, { sid: "native-1", ack: originalAck });
  f.questions.reset("native-2");
  const calls = [];
  await pollQuestions("native-2", {
    ...f, identity: { pid: 123, process_started_at: 1 },
    request: async (method, path, body) => {
      calls.push({ method, path, body });
      return path === "/health" ? { capabilities: { live_question_answers: 1 } } : { controls: [] };
    },
  });
  assert.equal(f.questions.acks.size, 0);
  assert.deepEqual(calls.find((item) => item.path.endsWith("/ack")), {
    method: "POST", path: "/api/v1/live-sessions/native-1/questions/answers/1/ack",
    body: originalAck,
  });
  assert.equal(f.calls.length, 0);
});

test("missing original audit evidence is visible and cannot block a new snapshot or replay an answer", async () => {
  for (const status of [404, 409]) {
    const f = fixture();
    f.questions.acks.set(1, { sid: "native-old", ack: {
      generation: "old-extension", request_id: "old-request", state: "accepted",
    } });
    const calls = [], logs = [];
    await pollQuestions("native-1", {
      ...f, identity: { pid: 123, process_started_at: 1 }, log: (value) => logs.push(value),
      request: async (_method, path) => {
        calls.push(path);
        if (path === "/health") return { capabilities: { live_question_answers: 1 } };
        if (path.endsWith("/ack")) throw Object.assign(new Error("record changed"), { status });
        return { controls: [] };
      },
    });
    assert.equal(f.questions.acks.size, 0);
    assert.ok(calls.some((path) => path.endsWith("/native-1/questions/poll")));
    assert.match(logs[0], /original audit record unavailable/);
    assert.equal(f.calls.length, 0);
  }
});

test("idle empty question polls are throttled until a question arrives or cooldown elapses", async () => {
  let clock = 1_000;
  const f = fixture();
  f.questions.reset("native-1");
  const paths = [];
  let healthCalls = 0;
  const getHealth = async () => {
    healthCalls += 1;
    return { capabilities: { live_question_answers: 1 } };
  };
  const options = {
    ...f,
    identity: { pid: 123, process_started_at: 1 },
    endpointKey: () => "http://127.0.0.1:9280",
    now: () => clock,
    getHealth,
    request: async (_method, path) => {
      paths.push(path);
      return { controls: [] };
    },
  };
  // First empty poll publishes snapshot.
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 1);
  assert.equal(healthCalls, 1);

  // Repeated empty polls inside the 10s idle window skip HTTP polling.
  clock += 2_000;
  await pollQuestions("native-1", options);
  clock += 4_000;
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 1);

  // Once a real question arrives, polling resumes immediately.
  f.questions.observe({ type: "tool.execution_start", data: { toolCallId: "t1", toolName: "ask_user" } }, "native-1");
  f.questions.observe({
    type: "user_input.requested",
    data: { requestId: "req-1", toolCallId: "t1", question: "Proceed?" },
  }, "native-1");
  clock += 2_000;
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 2);

  // After question completes and one empty snapshot publishes, cooldown resumes until 10s passes.
  f.questions.observe({ type: "user_input.completed", data: { requestId: "req-1" } }, "native-1");
  clock += 2_000;
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 3);
  clock += 5_000;
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 3);
  clock += 6_000;
  await pollQuestions("native-1", options);
  assert.equal(paths.filter((p) => p.endsWith("/questions/poll")).length, 4);
});

test("transient null health does not cache unsupported capability for questions", async () => {
  let clock = 1_000;
  const f = fixture();
  f.questions.reset("native-1");
  let healthAttempts = 0;
  let polls = 0;
  const options = {
    ...f,
    identity: { pid: 123, process_started_at: 1 },
    endpointKey: () => "http://127.0.0.1:9280",
    now: () => clock,
    getHealth: async () => {
      healthAttempts += 1;
      return healthAttempts === 1 ? null : { capabilities: { live_question_answers: 1 } };
    },
    request: async () => {
      polls += 1;
      return { controls: [] };
    },
  };
  await pollQuestions("native-1", options);
  assert.equal(polls, 0);
  clock += 2_000;
  await pollQuestions("native-1", options);
  assert.equal(healthAttempts, 2);
  assert.equal(polls, 1);
});

test("restarted extension rehydrates pending ask_user from structured sidecar and answers once", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-sidecar-"));
  const sid = "native-restart-1";
  const dir = join(root, sid);
  mkdirSync(dir, { recursive: true });
  writeFileSync(
    join(dir, "events.jsonl"),
    JSON.stringify({
      type: "tool.execution_start",
      data: {
        toolCallId: "tool-ask-1",
        toolName: "ask_user",
        arguments: {
          message: "Pick a deployment target",
          requestedSchema: { type: "object", properties: { target: { type: "string" } } },
        },
      },
    }) + "\n",
    "utf-8",
  );
  try {
    const before = new PendingQuestions({ stateRoot: root });
    before.observe({ type: "tool.execution_start", data: { toolCallId: "tool-ask-1", toolName: "ask_user" } }, sid);
    before.observe({
      type: "elicitation.requested",
      data: {
        requestId: "req-persist-1",
        toolCallId: "tool-ask-1",
        message: "Pick a deployment target",
        requestedSchema: { type: "object", properties: { target: { type: "string" } } },
      },
    }, sid);
    await before.persist();

    // Simulate a fresh extension host restart (empty in-memory state, no new CLI events).
    const restarted = new PendingQuestions({ stateRoot: root });
    const rpcCalls = [];
    const session = {
      rpc: {
        ui: {
          handlePendingElicitation: async (body) => { rpcCalls.push(body); return { success: true }; },
        },
      },
      log: async () => {},
    };
    const postedSnapshots = [];
    const acks = [];
    await pollQuestions(sid, {
      questions: restarted,
      identity: { pid: 456, process_started_at: 2 },
      session,
      endpointKey: () => "http://127.0.0.1:9280",
      request: async (method, path, body) => {
        if (path === "/health") return { capabilities: { live_question_answers: 1 } };
        if (path.endsWith("/poll")) {
          postedSnapshots.push(body);
          return {
            controls: [{
              id: 7,
              sender: "fleet-steward",
              body: {
                session_id: sid,
                generation: body.generation,
                request_id: "req-persist-1",
                family: "elicitation",
                action: "accept",
                content: { target: "canary" },
                expires_at: Date.now() / 1000 + 60,
              },
            }],
          };
        }
        if (path.endsWith("/ack")) {
          acks.push(body);
          return { acked: 1 };
        }
        throw new Error(`unexpected ${method} ${path}`);
      },
    });
    assert.equal(postedSnapshots.length, 1);
    assert.equal(postedSnapshots[0].requests.length, 1);
    assert.equal(postedSnapshots[0].requests[0].request_id, "req-persist-1");
    assert.equal(postedSnapshots[0].requests[0].answerable, true);
    assert.equal(rpcCalls.length, 1);
    assert.deepEqual(rpcCalls[0], {
      requestId: "req-persist-1",
      result: { action: "accept", content: { target: "canary" } },
    });
    assert.equal(acks.length, 1);
    assert.equal(acks[0].state, "accepted");

    // A second restart after apply() must NOT resurrect the already-answered request.
    const third = new PendingQuestions({ stateRoot: root });
    await third.ensureHydrated(sid);
    assert.equal(third.pending.size, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("restarted extension recovers open root ask_user from input-request-journal when sidecar is absent", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-journal-"));
  const sid = "native-journal-1";
  const dir = join(root, sid);
  const turnDir = join(dir, "input-request-journal", "turn-a");
  mkdirSync(turnDir, { recursive: true });
  writeFileSync(
    join(dir, "events.jsonl"),
    [
      JSON.stringify({
        type: "tool.execution_start",
        agentId: "subagent-1",
        data: { toolCallId: "tool-nested", toolName: "ask_user", arguments: { message: "Nested" } },
      }),
      JSON.stringify({
        type: "tool.execution_start",
        data: {
          toolCallId: "tool-open-1",
          toolName: "ask_user",
          arguments: {
            message: "Approve rollout?",
            requestedSchema: { type: "object", properties: { approve: { type: "boolean" } } },
          },
        },
      }),
    ].join("\n") + "\n",
    "utf-8",
  );
  writeFileSync(
    join(turnDir, "req-nested.json"),
    JSON.stringify({ sessionId: sid, requestId: "req-nested", toolCallId: "tool-nested", kind: "elicitation" }),
    "utf-8",
  );
  writeFileSync(
    join(turnDir, "req-journal-1.json"),
    JSON.stringify({ sessionId: sid, requestId: "req-journal-1", toolCallId: "tool-open-1", kind: "elicitation" }),
    "utf-8",
  );
  try {
    const recovered = new PendingQuestions({ stateRoot: root });
    await recovered.ensureHydrated(sid);
    assert.deepEqual([...recovered.pending.keys()], ["req-journal-1"]);
    const q = recovered.pending.get("req-journal-1");
    assert.equal(q.tool_call_id, "tool-open-1");
    assert.equal(q.message, "Approve rollout?");
    assert.equal(q.answerable, true);

    // Once completed in events.jsonl, a later restart must not resurrect it.
    writeFileSync(
      join(dir, "events.jsonl"),
      JSON.stringify({
        type: "tool.execution_start",
        data: { toolCallId: "tool-open-1", toolName: "ask_user", arguments: { message: "Approve rollout?" } },
      }) + "\n" + JSON.stringify({
        type: "human_response.recorded",
        data: { requestId: "req-journal-1", toolCallId: "tool-open-1" },
      }) + "\n" + JSON.stringify({
        type: "tool.execution_complete",
        data: { toolCallId: "tool-open-1", success: true },
      }) + "\n",
      "utf-8",
    );
    const afterComplete = new PendingQuestions({ stateRoot: root });
    await afterComplete.ensureHydrated(sid);
    assert.equal(afterComplete.pending.size, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("poll failure clears empty-poll cooldown and capability cache for immediate bridge-restart resync", async () => {
  let clock = 1_000;
  const f = fixture();
  f.questions.reset("native-1");
  let polls = 0;
  let healthCalls = 0;
  let failOnce = false;
  const options = {
    ...f,
    identity: { pid: 123, process_started_at: 1 },
    endpointKey: () => "http://127.0.0.1:9280",
    now: () => clock,
    getHealth: async () => {
      healthCalls += 1;
      return { capabilities: { live_question_answers: 1 } };
    },
    request: async () => {
      polls += 1;
      if (failOnce) {
        failOnce = false;
        throw Object.assign(new Error("registration stale"), { status: 409 });
      }
      return { controls: [] };
    },
  };
  await pollQuestions("native-1", options);
  assert.equal(polls, 1);
  // Advance past cooldown and simulate a 409 during bridge restart.
  clock += 11_000;
  failOnce = true;
  await assert.rejects(pollQuestions("native-1", options), /registration stale/);
  assert.equal(f.questions.lastEmptyPoll, null);
  assert.equal(f.questions.capability, null);
  // Next tick 2s later immediately rechecks health and re-publishes without waiting 10s.
  clock += 2_000;
  await pollQuestions("native-1", options);
  assert.equal(healthCalls, 2);
  assert.equal(polls, 3);
  assert.equal(PENDING_QUESTIONS_SIDECAR, "agent-bridge-pending-questions.json");
});

test("recovery preserves pending sidecar across assistant.turn_end and >2 MiB truncated transcript tail", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-trunc-"));
  const sid = "native-trunc-1";
  const dir = join(root, sid);
  mkdirSync(dir, { recursive: true });
  try {
    // Case 1: assistant.turn_end while ask_user is still open must NOT prune the sidecar.
    writeFileSync(
      join(dir, "events.jsonl"),
      [
        JSON.stringify({ type: "tool.execution_start", data: { toolCallId: "tool-1", toolName: "ask_user", arguments: { message: "Still waiting" } } }),
        JSON.stringify({ type: "assistant.turn_end", data: {} }),
      ].join("\n") + "\n",
      "utf-8",
    );
    const first = new PendingQuestions({ stateRoot: root });
    first.observe({ type: "tool.execution_start", data: { toolCallId: "tool-1", toolName: "ask_user" } }, sid);
    first.observe({
      type: "elicitation.requested",
      data: { requestId: "req-turn-end", toolCallId: "tool-1", message: "Still waiting" },
    }, sid);
    await first.persist();

    const afterTurnEnd = new PendingQuestions({ stateRoot: root });
    await afterTurnEnd.ensureHydrated(sid);
    assert.deepEqual([...afterTurnEnd.pending.keys()], ["req-turn-end"]);

    // Case 2: >2 MiB of later non-closing events pushes tool.execution_start outside the tail;
    // sidecar must remain preserved (not pruned) until positive closure evidence appears.
    const fillerLine = JSON.stringify({
      type: "session.warning",
      data: { message: "x".repeat(4000) },
    }) + "\n";
    writeFileSync(
      join(dir, "events.jsonl"),
      JSON.stringify({ type: "tool.execution_start", data: { toolCallId: "tool-1", toolName: "ask_user", arguments: { message: "Still waiting" } } })
        + "\n" + fillerLine.repeat(600),
      "utf-8",
    );
    const afterTruncation = new PendingQuestions({ stateRoot: root });
    await afterTruncation.ensureHydrated(sid);
    assert.deepEqual([...afterTruncation.pending.keys()], ["req-turn-end"]);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("apply rechecks ownership and deadline after persisting before calling native RPC", async () => {
  const f = fixture();
  let current = true;
  let clock = 10_000;
  f.control.body.expires_at = 20;
  f.questions.persist = async () => {
    current = false;
    clock = 30_000;
  };
  const outcome = await f.questions.apply(f.control, f.session, {
    isCurrent: () => current,
    now: () => clock,
  });
  assert.equal(outcome.state, "rejected");
  assert.equal(f.calls.length, 0);
  // Pre-RPC rejection preserves the still-open pending question for future recovery/answering.
  assert.equal(f.questions.pending.has("question-1"), true);
  assert.equal(f.questions.resolved.includes("question-1"), false);
});

test("journal recovery enforces mode/source exclusions, handles supersession, and respects concurrent closure", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-edges-"));
  const sid = "native-edges-1";
  const dir = join(root, sid);
  const turnDir = join(dir, "input-request-journal", "turn-latest");
  mkdirSync(turnDir, { recursive: true });
  try {
    // 1. Excluded URL/sourced elicitations in journal are never recovered as answerable.
    writeFileSync(
      join(dir, "events.jsonl"),
      [
        JSON.stringify({ type: "assistant.turn_start", data: { turnId: "turn-latest" } }),
        JSON.stringify({ type: "tool.execution_start", data: { toolCallId: "tool-url", toolName: "ask_user", arguments: { message: "Open URL", mode: "url" } } }),
        JSON.stringify({ type: "tool.execution_start", data: { toolCallId: "tool-sup", toolName: "ask_user", arguments: { message: "Choose" } } }),
      ].join("\n") + "\n",
      "utf-8",
    );
    writeFileSync(
      join(turnDir, "req-url.json"),
      JSON.stringify({ sessionId: sid, requestId: "req-url", toolCallId: "tool-url", kind: "elicitation", mode: "url" }),
      "utf-8",
    );
    // 2. Old sidecar entry for tool-sup is superseded by a newer journal request for the same tool_call_id.
    writeFileSync(
      join(dir, PENDING_QUESTIONS_SIDECAR),
      JSON.stringify({
        schema_version: 1,
        session_id: sid,
        updated_at: (Date.now() - 60_000) / 1000,
        requests: [{
          family: "elicitation", request_id: "req-old", tool_call_id: "tool-sup",
          message: "Choose", requested_schema: null, choices: null, allow_freeform: true,
          answerable: true, reason: null,
        }],
        resolved_request_ids: [],
      }),
      "utf-8",
    );
    writeFileSync(
      join(turnDir, "req-new.json"),
      JSON.stringify({ sessionId: sid, requestId: "req-new", toolCallId: "tool-sup", kind: "elicitation" }),
      "utf-8",
    );
    const superseded = new PendingQuestions({ stateRoot: root });
    await superseded.ensureHydrated(sid);
    assert.deepEqual([...superseded.pending.keys()], ["req-new"]);
    assert.equal(superseded.pending.has("req-url"), false);

    // 3. Tool completion arriving concurrently while hydration is in flight prevents resurrection.
    const concurrent = new PendingQuestions({ stateRoot: root });
    const hydrating = concurrent.ensureHydrated(sid);
    concurrent.observe({ type: "tool.execution_complete", data: { toolCallId: "tool-sup", success: true } }, sid);
    await hydrating;
    assert.equal(concurrent.pending.size, 0);

    // 4. Recovered tool correlation lets a replacement request for the same tool_call_id stay answerable.
    const replaced = new PendingQuestions({ stateRoot: root });
    await replaced.ensureHydrated(sid);
    replaced.observe({
      type: "elicitation.requested",
      data: { requestId: "req-replacement", toolCallId: "tool-sup", message: "Choose v2" },
    }, sid);
    assert.equal(replaced.pending.get("req-replacement")?.answerable, true);

    // 5. After submitting the newest journal request (req-new), restarting before tool completion
    // must NOT resurrect the older superseded journal request (req-old).
    const submitSession = {
      rpc: { ui: { handlePendingElicitation: async () => ({ success: true }) } },
      log: async () => {},
    };
    await superseded.apply({
      id: 9,
      sender: "controller",
      body: {
        session_id: sid,
        generation: superseded.generation,
        request_id: "req-new",
        family: "elicitation",
        action: "accept",
        content: { x: "y" },
        expires_at: Date.now() / 1000 + 60,
      },
    }, submitSession);
    const afterSubmitRestart = new PendingQuestions({ stateRoot: root });
    await afterSubmitRestart.ensureHydrated(sid);
    assert.equal(afterSubmitRestart.pending.size, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("full-transcript verification prunes sidecar when completion occurred before the 2 MiB tail", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-closed-tail-"));
  const sid = "native-closed-tail-1";
  const dir = join(root, sid);
  mkdirSync(dir, { recursive: true });
  try {
    const fillerLine = JSON.stringify({ type: "session.warning", data: { message: "w".repeat(4000) } }) + "\n";
    writeFileSync(
      join(dir, "events.jsonl"),
      [
        JSON.stringify({ type: "tool.execution_start", data: { toolCallId: "tool-closed", toolName: "ask_user", arguments: { message: "Old" } } }),
        JSON.stringify({ type: "tool.execution_complete", data: { toolCallId: "tool-closed", success: true } }),
      ].join("\n") + "\n" + fillerLine.repeat(600),
      "utf-8",
    );
    writeFileSync(
      join(dir, PENDING_QUESTIONS_SIDECAR),
      JSON.stringify({
        schema_version: 1,
        session_id: sid,
        updated_at: Date.now() / 1000,
        requests: [{
          family: "elicitation", request_id: "req-closed-old", tool_call_id: "tool-closed",
          message: "Old", requested_schema: null, choices: null, allow_freeform: true,
          answerable: true, reason: null,
        }],
        resolved_request_ids: [],
      }),
      "utf-8",
    );
    const recovered = new PendingQuestions({ stateRoot: root });
    await recovered.ensureHydrated(sid);
    assert.equal(recovered.pending.size, 0);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("session reset cancels pending persist timer and never deletes the next session's sidecar", async () => {
  const root = mkdtempSync(join(tmpdir(), "ab-q-reset-timer-"));
  const sidA = "native-sess-a";
  const sidB = "native-sess-b";
  mkdirSync(join(root, sidA), { recursive: true });
  mkdirSync(join(root, sidB), { recursive: true });
  const sidecarB = join(root, sidB, PENDING_QUESTIONS_SIDECAR);
  writeFileSync(
    sidecarB,
    JSON.stringify({
      schema_version: 1,
      session_id: sidB,
      updated_at: Date.now() / 1000,
      requests: [{
        family: "elicitation", request_id: "req-b", tool_call_id: "tool-b",
        message: "Keep B", requested_schema: null, choices: null, allow_freeform: true,
        answerable: true, reason: null,
      }],
      resolved_request_ids: [],
    }),
    "utf-8",
  );
  try {
    const q = new PendingQuestions({ stateRoot: root });
    await q.ensureHydrated(sidA);
    q.observe({ type: "tool.execution_start", data: { toolCallId: "tool-a", toolName: "ask_user" } }, sidA);
    q.observe({ type: "elicitation.requested", data: { requestId: "req-a", toolCallId: "tool-a", message: "A" } }, sidA);
    // Immediately switch to sidB before sidA's 0ms timer fires.
    q.reset(sidB);
    await new Promise((resolve) => setTimeout(resolve, 25));
    await q.ensureHydrated(sidB);
    assert.deepEqual([...q.pending.keys()], ["req-b"]);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
