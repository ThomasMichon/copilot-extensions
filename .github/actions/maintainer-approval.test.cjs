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

function fakeGithub({ author = "carol", head = HEAD, heads, reviews = [], checks = [], open } = {}) {
  const calls = { created: [], updated: [] };
  const sequence = heads || [head, head];
  let pulls = 0;
  const list = (data) => Object.assign(async () => ({ data }), { data });
  const rest = {
    pulls: {
      get: async () => ({ data: { state: "open", base: { ref: "dev" }, user: user(author),
        head: { sha: sequence[Math.min(pulls++, sequence.length - 1)] } } }),
      listReviews: list(reviews),
      list: list(open || [{ number: 7, head: { sha: head } }]),
    },
    repos: {
      getContent: async ({ ref }) => {
        assert.equal(ref, "dev");
        return { data: { content: Buffer.from("* @alice @bob\n").toString("base64"), encoding: "base64" } };
      },
    },
    checks: {
      listForRef: list(checks),
      create: async (args) => { calls.created.push(args); },
      update: async (args) => { calls.updated.push(args); },
    },
  };
  const github = { rest, paginate: async (method) => method.data };
  return { github, calls };
}

const context = { repo: { owner: "o", repo: "r" }, serverUrl: "https://github.com", runId: 1 };
const core = { info() {} };

test("publish creates a failing check and settles older owned runs on the head", async () => {
  const owned = { id: 11, name: gate.CONTEXT, app: { slug: "github-actions" },
    external_id: "maintainer-approval:" + "0".repeat(64), conclusion: "success" };
  const foreign = { id: 12, name: gate.CONTEXT, app: { slug: "github-actions" }, external_id: "", conclusion: "success" };
  const { github, calls } = fakeGithub({ checks: [owned, foreign] });
  const result = await gate.publish({ github, context, core, number: 7 });
  assert.equal(result.conclusion, "failure");
  assert.equal(calls.created.length, 1);
  assert.equal(calls.created[0].head_sha, HEAD);
  assert.equal(calls.created[0].conclusion, "failure");
  assert.deepEqual(calls.updated.map((u) => [u.check_run_id, u.conclusion]), [[11, "failure"]]);
});

test("publish succeeds on a current-head Maintainer approval", async () => {
  const { github, calls } = fakeGithub({ reviews: [review("alice", "APPROVED")] });
  assert.equal((await gate.publish({ github, context, core, number: 7 })).conclusion, "success");
  assert.equal(calls.created[0].conclusion, "success");
});

test("publish skips when the head moves during evaluation", async () => {
  const { github, calls } = fakeGithub({ heads: [HEAD, OLD] });
  assert.equal(await gate.publish({ github, context, core, number: 7 }), null);
  assert.equal(calls.created.length, 0);
});

test("reconcileHead re-evaluates open dev PRs matching the reviewed head", async () => {
  const { github, calls } = fakeGithub({ open: [{ number: 7, head: { sha: HEAD } }, { number: 8, head: { sha: OLD } }] });
  const results = await gate.reconcileHead({ github, context, core, headSha: HEAD });
  assert.deepEqual(results.map((r) => r.number), [7]);
  assert.equal(calls.created.length, 1);
  await assert.rejects(gate.reconcileHead({ github, context, core, headSha: "not-a-sha" }), /Invalid head/);
});
