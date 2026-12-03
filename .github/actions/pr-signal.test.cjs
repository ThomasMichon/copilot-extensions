const test = require("node:test");
const assert = require("node:assert/strict");
const signal = require("./pr-signal.cjs");

const HEAD = "a".repeat(40);
const OTHER = "b".repeat(40);
const repo = { owner: "o", repo: "r" };

function fakeGithub(prs, legacy = []) {
  const calls = { statuses: [], repaired: [] };
  const github = {
    paginate: async (fn, args) => (await fn(args)).data,
    rest: {
      pulls: {
        list: async ({ state, base }) => ({ data: prs.filter((p) => p.state === state && p.base.ref === base) }),
        get: async ({ pull_number }) => ({ data: prs.find((p) => p.number === pull_number) }),
      },
      repos: {
        createCommitStatus: async (args) => { calls.statuses.push(args); return { data: { id: 7 } }; },
      },
      checks: {
        listForRef: async ({ ref, check_name }) => ({ data: { check_runs: legacy
          .filter((run) => run.head_sha === ref && run.name === check_name) } }),
        update: async (args) => { calls.repaired.push(args); return { data: {} }; },
      },
    },
  };
  return { github, calls };
}

function pr(number, sha, { state = "open", base = "dev", login = "someone" } = {}) {
  return { number, state, draft: false, user: { login }, head: { sha }, base: { ref: base, sha: OTHER } };
}

function runContext(run) {
  return { eventName: "workflow_run", repo, payload: { workflow_run: { name: `${signal.SIGNAL} `, path: signal.SIGNAL_PATH, ...run } },
    serverUrl: "https://github.com", runId: 1 };
}

const core = { info() {} };

test("workflow_run selects open dev PRs on the signalled head, including fork PRs without numbers", async () => {
  const { github } = fakeGithub([pr(1, HEAD), pr(2, OTHER), pr(3, HEAD, { base: "main" }), pr(4, HEAD, { state: "closed" })]);
  const { pulls } = await signal.resolvePulls({ github, context: runContext({ head_sha: HEAD, pull_requests: [] }), base: "dev" });
  assert.deepEqual(pulls.map((p) => p.number), [1]);
});

test("signal PR numbers are re-read and dropped once closed or retargeted", async () => {
  const { github } = fakeGithub([pr(5, OTHER), pr(6, HEAD, { base: "main" })]);
  const context = runContext({ head_sha: HEAD, pull_requests: [{ number: 5 }, { number: 6 }] });
  const { pulls } = await signal.resolvePulls({ github, context, base: "dev" });
  assert.deepEqual(pulls.map((p) => [p.number, p.head_sha]), [[5, OTHER]]);
});

test("a push away from a shared head also selects the peer left on the departed head", async () => {
  const NEW = "c".repeat(40);
  const { github } = fakeGithub([pr(1, NEW), pr(2, HEAD), pr(3, OTHER)]);
  const context = runContext({ head_sha: NEW, pull_requests: [{ number: 1 }],
    display_title: `Pull request signal ${HEAD}` });
  const { pulls } = await signal.resolvePulls({ github, context, base: "dev" });
  assert.deepEqual(pulls.map((p) => [p.number, p.head_sha]), [[1, NEW], [2, HEAD]]);
  assert.deepEqual(signal.groupByHead([...pulls, { number: 4, head_sha: HEAD }]),
    [{ head: NEW, numbers: [1] }, { head: HEAD, numbers: [2, 4] }]);
  for (const display_title of ["Pull request signal ", "Pull request signal main", `x ${HEAD}`]) {
    assert.equal(signal.selection(runContext({ head_sha: NEW, display_title })).departedSha, null);
  }
});

test("accepts the signal by workflow path whatever its run name", () => {
  for (const name of ["Pull request signal ", `Pull request signal ${HEAD}`]) {
    assert.equal(signal.selection(runContext({ name, head_sha: OTHER })).headSha, OTHER);
  }
});

test("rejects other triggering workflows, malformed heads and dispatch numbers", () => {
  assert.throws(() => signal.selection({ eventName: "workflow_run", payload: { workflow_run: { name: "CI", path: ".github/workflows/ci.yml", head_sha: HEAD } } }));
  assert.throws(() => signal.selection({ eventName: "workflow_run", payload: { workflow_run: { name: signal.SIGNAL, head_sha: HEAD } } }));
  assert.throws(() => signal.selection(runContext({ head_sha: "main" })));
  assert.throws(() => signal.selection({ eventName: "workflow_dispatch", payload: { inputs: { pull_request_number: "1;x" } } }));
  assert.throws(() => signal.selection({ eventName: "pull_request_target", payload: {} }));
  assert.deepEqual(signal.selection({ eventName: "workflow_dispatch", payload: { inputs: { pull_request_number: "12" } } }),
    { headSha: null, departedSha: null, numbers: [12] });
});

test("finishStatus passes only when the PR is still open on the evaluated head", async () => {
  const { github, calls } = fakeGithub([pr(1, HEAD), pr(2, OTHER)]);
  const base = { github, context: runContext({ head_sha: HEAD }), core, name: "guard", base: "dev" };
  assert.equal(await signal.finishStatus({ ...base, number: 1, headSha: HEAD, outcome: "success" }), true);
  assert.equal(await signal.finishStatus({ ...base, number: 1, headSha: HEAD, outcome: "failure" }), false);
  assert.equal(await signal.finishStatus({ ...base, number: 2, headSha: HEAD, outcome: "success" }), false);
  assert.deepEqual(calls.statuses.map((c) => [c.sha, c.context, c.state]),
    [[HEAD, "guard", "success"], [HEAD, "guard", "failure"], [HEAD, "guard", "failure"]]);
  assert.match(calls.statuses[2].description, /superseded/);
  assert.ok(calls.statuses.every((c) => c.description.length <= 140));
});

test("finishStatus supersedes a final write whose response is lost, then rethrows", async () => {
  const { github, calls } = fakeGithub([pr(1, HEAD)]);
  const create = github.rest.repos.createCommitStatus;
  github.rest.repos.createCommitStatus = async (args) => {
    const result = await create(args);
    if (args.state === "success") throw new Error("response lost after write");
    return result;
  };
  await assert.rejects(signal.finishStatus({ github, context: runContext({ head_sha: HEAD }), core,
    name: "guard", base: "dev", number: 1, headSha: HEAD, outcome: "success" }), /response lost/);
  assert.deepEqual(calls.statuses.map((c) => c.state), ["success", "failure"]);
  assert.match(calls.statuses[1].description, /could not be confirmed/);
});

test("finishStatus completes legacy check runs of the same name with its decision", async () => {
  const run = (id, overrides = {}) => ({ id, name: "guard", head_sha: HEAD, app: { slug: "github-actions" },
    status: "completed", conclusion: "failure", details_url: "https://github.com/o/r/actions/runs/3", ...overrides });
  const legacy = [run(1), run(2, { status: "queued", conclusion: null }), run(3, { conclusion: "success" }),
    run(4, { name: "other" })];
  const { github, calls } = fakeGithub([pr(1, HEAD)], legacy);
  const base = { github, context: runContext({ head_sha: HEAD }), core, name: "guard", base: "dev", number: 1, headSha: HEAD };
  assert.equal(await signal.finishStatus({ ...base, outcome: "failure" }), false);
  assert.deepEqual(calls.repaired.map((r) => [r.check_run_id, r.conclusion]), [[2, "failure"]]);
  assert.equal(await signal.finishStatus({ ...base, outcome: "success" }), true);
  assert.deepEqual(calls.repaired.slice(1).map((r) => [r.check_run_id, r.conclusion]), [[1, "success"], [2, "success"]]);
});

test("finishStatus does not report success when the PR moves during legacy repair", async () => {
  const pull = pr(1, HEAD);
  const { github, calls } = fakeGithub([pull], [{ id: 1, name: "guard", head_sha: HEAD,
    app: { slug: "github-actions" }, status: "completed", conclusion: "failure",
    details_url: "https://github.com/o/r/actions/runs/3" }]);
  const context = runContext({ head_sha: HEAD });
  const update = github.rest.checks.update;
  github.rest.checks.update = async (args) => {
    assert.deepEqual(calls.statuses.map((status) => status.state), ["pending"]);
    pull.head = { sha: OTHER };
    return update(args);
  };
  await signal.startStatus({ github, context, name: "guard", headSha: HEAD });
  assert.equal(await signal.finishStatus({ github, context, core, name: "guard",
    base: "dev", number: 1, headSha: HEAD, outcome: "success" }), false);
  assert.deepEqual(calls.statuses.map((status) => [status.sha, status.state]), [[HEAD, "pending"], [HEAD, "failure"]]);
});

test("startStatus publishes a pending commit status on the head", async () => {
  const { github, calls } = fakeGithub([]);
  assert.equal(await signal.startStatus({ github, context: runContext({}), name: "guard", headSha: HEAD }), 7);
  assert.deepEqual([calls.statuses[0].sha, calls.statuses[0].context, calls.statuses[0].state], [HEAD, "guard", "pending"]);
  await assert.rejects(signal.startStatus({ github, context: runContext({}), name: "guard", headSha: "x" }));
});
