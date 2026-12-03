const test = require("node:test");
const assert = require("node:assert/strict");
const gate = require("./maintainer-approval.cjs");

const HEAD = "a".repeat(40);
const OLD = "b".repeat(40);
const ROSTER = gate.parseRoster("# comment\n*  @Alice @bob\n/.github/  @Alice\n");

const user = (login, type = "User") => ({ login, type });
const pr = (author, head = HEAD) => ({ user: user(author), head: { sha: head } });
const review = (login, state, commit = HEAD, type = "User") => ({ user: user(login, type), state, commit_id: commit });

test("parseRoster reads only the root entry and rejects a missing or empty roster", () => {
  assert.deepEqual([...ROSTER], ["alice", "bob"]);
  assert.throws(() => gate.parseRoster("/docs/ @alice\n"), /no root/);
  assert.throws(() => gate.parseRoster("* @org/team\n"), /empty/);
});

test("non-Maintainer author needs a Maintainer approval on the exact current head", () => {
  assert.equal(gate.decide(pr("carol"), [], ROSTER).ok, false);
  assert.equal(gate.decide(pr("carol"), [review("alice", "APPROVED", OLD)], ROSTER).ok, false);
  assert.equal(gate.decide(pr("carol"), [review("alice", "APPROVED")], ROSTER).ok, true);
});

test("non-Maintainer and Copilot approvals do not satisfy a contributor PR", () => {
  const reviews = [review("dave", "APPROVED"), review("Copilot", "APPROVED", HEAD, "Bot")];
  assert.equal(gate.decide(pr("carol"), reviews, ROSTER).ok, false);
});

test("a Maintainer cannot satisfy the gate by approving their own PR", () => {
  assert.equal(gate.decide(pr("alice"), [review("alice", "APPROVED")], ROSTER).ok, false);
  assert.equal(gate.decide(pr("alice"), [review("bob", "APPROVED")], ROSTER).ok, true);
});

test("a Maintainer's latest CHANGES_REQUESTED blocks until approved or dismissed", () => {
  const requested = review("bob", "CHANGES_REQUESTED", OLD);
  const blocked = gate.decide(pr("carol"), [requested, review("alice", "APPROVED")], ROSTER);
  assert.equal(blocked.ok, false);
  assert.match(blocked.summary, /bob/);
  assert.equal(gate.decide(pr("carol"), [requested, review("bob", "APPROVED")], ROSTER).ok, true);
  assert.equal(gate.decide(pr("carol"), [requested, review("bob", "DISMISSED"), review("alice", "APPROVED")], ROSTER).ok, true);
  assert.equal(gate.decide(pr("alice"), [requested, review("Copilot", "COMMENTED", HEAD, "Bot")], ROSTER).ok, false);
});

test("COMMENTED reviews never override an earlier decisive review", () => {
  const reviews = [review("bob", "CHANGES_REQUESTED"), review("bob", "COMMENTED")];
  assert.equal(gate.decide(pr("carol"), [...reviews, review("alice", "APPROVED")], ROSTER).ok, false);
  const approved = [review("alice", "APPROVED"), review("alice", "COMMENTED")];
  assert.equal(gate.decide(pr("carol"), approved, ROSTER).ok, true);
});

test("Maintainer author passes with a Copilot review on the current head only", () => {
  for (const login of ["Copilot", "copilot-pull-request-reviewer[bot]"]) {
    assert.equal(gate.decide(pr("alice"), [review(login, "COMMENTED", HEAD, "Bot")], ROSTER).ok, true);
  }
  assert.equal(gate.decide(pr("alice"), [review("Copilot", "COMMENTED", OLD, "Bot")], ROSTER).ok, false);
  assert.equal(gate.decide(pr("alice"), [review("Copilot", "COMMENTED", HEAD, "User")], ROSTER).ok, false);
});

// `state` is consulted on every API call, so tests can mutate it between reads.
function fakeGithub(state) {
  const calls = { created: [], updated: [], reads: 0 };
  const list = (fn) => Object.assign(async (args) => ({ data: fn(args) }), { fn });
  const rest = {
    pulls: {
      list: list(() => state.prs.map((p) => ({ number: p.number, head: { sha: p.head } }))),
      get: async ({ pull_number }) => {
        calls.reads++;
        state.onRead?.(calls.reads);
        const p = state.prs.find((x) => x.number === pull_number);
        return { data: { state: "open", base: { ref: "dev" }, user: user(p.author), head: { sha: p.head } } };
      },
      listReviews: list(({ pull_number }) => state.prs.find((x) => x.number === pull_number).reviews || []),
    },
    repos: {
      getContent: async ({ ref }) => {
        assert.equal(ref, "dev");
        return { data: { content: Buffer.from("* @alice @bob\n").toString("base64"), encoding: "base64" } };
      },
    },
    checks: {
      listForRef: list(() => state.checks || []),
      create: async (args) => { calls.created.push(args); return { data: { id: 100 + calls.created.length } }; },
      update: async (args) => { calls.updated.push(args); },
    },
  };
  const github = { rest, paginate: async (method, args) => (await method(args)).data };
  return { github, calls };
}

const context = { repo: { owner: "o", repo: "r" }, serverUrl: "https://github.com", runId: 1 };
const core = { info() {} };
// The run's own pending check is the first one it creates (id 101).
const final = (calls) => calls.updated.find((u) => u.check_run_id === 101);
const settled = (calls) => calls.updated.map((u) => [u.check_run_id, u.conclusion]);

const owned = (id, extra) => ({ id, name: gate.CONTEXT, app: { slug: "github-actions" },
  external_id: "maintainer-approval:" + "0".repeat(64), status: "completed", conclusion: "success", ...extra });

test("publishHead starts a pending check, then settles it and older owned runs on the head", async () => {
  const foreign = { id: 12, name: gate.CONTEXT, app: { slug: "github-actions" }, external_id: "", conclusion: "success" };
  const abandoned = owned(13, { status: "in_progress", conclusion: null });
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    checks: [owned(11), foreign, abandoned] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.equal(result.conclusion, "failure");
  assert.deepEqual(calls.created.map((c) => [c.head_sha, c.status]), [[HEAD, "in_progress"]]);
  assert.match(calls.created[0].external_id, /^maintainer-approval:[a-f0-9]{64}$/);
  assert.deepEqual(settled(calls), [[101, "failure"], [11, "failure"], [13, "failure"]]);
});

test("an earlier run with the same completed result is left untouched", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  await gate.publishHead({ github, context, core, headSha: HEAD });
  const same = owned(11, { conclusion: "failure", external_id: final(calls).external_id });
  const again = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }], checks: [same] });
  await gate.publishHead({ github: again.github, context, core, headSha: HEAD });
  assert.deepEqual(settled(again.calls), [[101, "failure"]]);
});

test("publishHead succeeds on a current-head Maintainer approval and ignores other heads", async () => {
  const { github, calls } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] },
    { number: 8, author: "carol", head: OLD },
  ] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.deepEqual([result.conclusion, result.numbers], ["success", [7]]);
  assert.equal(final(calls).conclusion, "success");
});

test("every open PR sharing the head must pass, whichever PR triggered the run", async () => {
  const { github, calls } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] },
    { number: 8, author: "dave", head: HEAD },
  ] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.deepEqual([result.conclusion, result.numbers], ["failure", [7, 8]]);
  assert.match(final(calls).output.summary, /#8: PR author dave is not a Maintainer/);
});

test("a review landing mid-evaluation is settled from the newer snapshot", async () => {
  const pr7 = { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] };
  const state = { prs: [pr7], onRead: (n) => {
    if (n === 2) pr7.reviews = [review("alice", "APPROVED"), review("bob", "CHANGES_REQUESTED")];
  } };
  const { github, calls } = fakeGithub(state);
  assert.equal((await gate.publishHead({ github, context, core, headSha: HEAD })).conclusion, "failure");
  assert.equal(calls.created.length, 1);
  assert.match(final(calls).output.summary, /bob/);
});

test("publishHead gives up rather than settling while reviews keep changing", async () => {
  const pr7 = { number: 7, author: "carol", head: HEAD, reviews: [] };
  const { github, calls } = fakeGithub({ prs: [pr7], onRead: (n) => { pr7.reviews = [review("dave", "APPROVED", HEAD + n)]; } });
  await assert.rejects(gate.publishHead({ github, context, core, headSha: HEAD }), /kept changing/);
  assert.deepEqual(settled(calls), [[101, "failure"]]);
  assert.match(final(calls).output.summary, /kept changing/);
  assert.match(final(calls).external_id, /^maintainer-approval:[a-f0-9]{64}$/);
});

test("an evaluation error settles an earlier owned success to failure and rethrows", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }], checks: [owned(11)],
    onRead: () => { throw new Error("API unavailable"); } });
  await assert.rejects(gate.publishHead({ github, context, core, headSha: HEAD }), /API unavailable/);
  assert.equal(calls.created[0].status, "in_progress");
  assert.deepEqual(settled(calls), [[101, "failure"], [11, "failure"]]);
});

test("the original evaluation error surfaces even when failing closed also fails", async () => {
  const { github } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    onRead: () => { throw new Error("API unavailable"); } });
  github.rest.checks.update = async () => { throw new Error("checks down"); };
  const warnings = [];
  await assert.rejects(gate.publishHead({ github, context, core: { info() {}, warning: (m) => warnings.push(m) },
    headSha: HEAD }), /API unavailable/);
  assert.match(warnings[0], /checks down/);
});

test("a roster push to dev re-evaluates every open dev head; other refs are rejected", async () => {
  const { github } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: OLD }, { number: 8, author: "dave", head: HEAD },
    { number: 9, author: "erin", head: OLD },
  ] });
  const push = (ref) => ({ ...context, eventName: "push", ref, payload: {} });
  assert.deepEqual(await gate.resolveHeads({ github, context: push("refs/heads/dev") }), [HEAD, OLD]);
  await assert.rejects(gate.resolveHeads({ github, context: push("refs/heads/main") }), /Unexpected push ref/);
});

test("signal and dispatch events defer to the shared PR-signal selection", async () => {
  const { github } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  const dispatch = { ...context, eventName: "workflow_dispatch", payload: { inputs: { pull_request_number: "7" } } };
  assert.deepEqual(await gate.resolveHeads({ github, context: dispatch }), [HEAD]);
});

test("a head no open PR uses any more fails rather than keeping an earlier success", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 8, author: "carol", head: OLD }], checks: [owned(11)] });
  assert.equal(await gate.publishHead({ github, context, core, headSha: HEAD }), null);
  assert.deepEqual(settled(calls), [[101, "failure"], [11, "failure"]]);
  assert.match(final(calls).output.summary, /No open dev pull request/);
  await assert.rejects(gate.publishHead({ github, context, core, headSha: "not-a-sha" }), /Invalid head/);
});
