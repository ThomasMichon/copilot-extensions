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

test("groupPullsByHead groups full PR summaries per head in ascending PR order", () => {
  const p2 = { number: 2, head_sha: HEAD, base_sha: OTHER, author: "bob", draft: false };
  const p1 = { number: 1, head_sha: HEAD, base_sha: OTHER, author: "alice", draft: false };
  const p3 = { number: 3, head_sha: OTHER, base_sha: HEAD, author: "carol", draft: true };
  assert.deepEqual(signal.groupPullsByHead([p2, p3, p1]), [
    { head: HEAD, numbers: [1, 2], pulls: [p1, p2] },
    { head: OTHER, numbers: [3], pulls: [p3] },
  ]);
});

test("only a sole current PR stays on the resolver; other selected obligations survive", () => {
  const current = { number: 1, head_sha: HEAD };
  const departed = { number: 2, head_sha: OTHER };
  const peer = { number: 3, head_sha: HEAD };
  const group = signal.groupPullsByHead([current])[0];
  assert.deepEqual(signal.routeGuardGroups([current], HEAD), { inline: group, fallback: [] });
  for (const [pulls, allowed] of [
    [[current, departed], HEAD], [[current, peer], HEAD], [[departed], HEAD],
    [[current], ""], [[], HEAD],
  ]) {
    assert.deepEqual(signal.routeGuardGroups(pulls, allowed), {
      inline: null, fallback: signal.groupPullsByHead(pulls),
    });
  }
});

test("finishStatus accepts a shared-head numbers array and stays current while any PR remains open on head", async () => {
  const { github, calls } = fakeGithub([pr(1, OTHER), pr(2, HEAD)]);
  const base = { github, context: runContext({ head_sha: HEAD }), core, name: "guard", base: "dev" };
  assert.equal(await signal.finishStatus({ ...base, numbers: [1, 2], headSha: HEAD, outcome: "success" }), true);
  assert.equal(calls.statuses[0].state, "success");
});

test("selectReviewPulls skips ineligible/covered PRs and fails safe on API errors", async () => {
  const BOT = "copilot-pull-request-reviewer[bot]";
  const NOW = Date.parse("2026-12-16T23:00:00Z");
  const makePr = (number, author = "alice", overrides = {}) => ({
    number, head_sha: HEAD, base_sha: OTHER, author, draft: false, ...overrides,
  });
  const state = {
    1: { collab: true, pending: [], events: [], reviews: [] }, // needs nudge
    2: { collab: false, pending: [], events: [], reviews: [] }, // non-collaborator -> skip
    3: { collab: true, pending: [{ login: BOT, type: "Bot" }], events: [], reviews: [] }, // pending -> skip
    4: { collab: true, pending: [], events: [], reviews: [{ user: { login: BOT, type: "Bot" }, state: "COMMENTED", commit_id: HEAD, submitted_at: "2026-12-16T22:50:00Z" }] }, // reviewed -> skip
    5: { collab: true, pending: [], events: [], reviews: [{ user: { login: BOT, type: "Bot" }, state: "DISMISSED", commit_id: HEAD, submitted_at: "2026-12-16T22:50:00Z" }] }, // dismissed -> needs nudge
    6: { collab: true, pending: [], events: [{ event: "review_requested", requested_reviewer: { login: "Copilot", type: "Bot" }, created_at: "2026-12-16T22:57:00Z" }], reviews: [] }, // within 5m grace -> skip
    7: { collab: true, pending: [], events: [{ event: "review_requested", requested_reviewer: { login: "Copilot", type: "Bot" }, created_at: "2026-12-16T22:54:00Z" }], reviews: [] }, // past 5m grace -> needs nudge
    8: { error: new Error("rate limited") }, // transient API error -> fail safe include
  };
  const github = {
    paginate: async (fn, args) => (await fn(args)).data,
    rest: {
      repos: {
        checkCollaborator: async ({ username }) => {
          const entry = Object.values(state).find((s) => s.username === username);
          if (username === "outsider") throw Object.assign(new Error("not found"), { status: 404 });
          if (username === "flaky") throw state[8].error;
          return { data: {} };
        },
      },
      pulls: {
        listRequestedReviewers: async ({ pull_number }) => ({ data: { users: state[pull_number].pending } }),
        listReviews: async ({ pull_number }) => ({ data: state[pull_number].reviews }),
      },
      issues: {
        listEventsForTimeline: async ({ issue_number }) => ({ data: state[issue_number].events }),
      },
    },
  };
  const warnings = [];
  const pulls = [
    makePr(1), makePr(2, "outsider"), makePr(3), makePr(4), makePr(5),
    makePr(6), makePr(7), makePr(8, "flaky"), makePr(9, "alice", { draft: true }),
  ];
  const selected = await signal.selectReviewPulls({
    github, context: runContext({ head_sha: HEAD }),
    core: { info() {}, warning: (m) => warnings.push(m) }, pulls, now: NOW,
  });
  assert.deepEqual(selected.map((p) => p.number), [1, 5, 7, 8]);
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /PR #8/);
  // Manual dispatch never pre-selects review requests.
  assert.deepEqual(await signal.selectReviewPulls({
    github, context: { eventName: "workflow_dispatch", repo, payload: {} }, core, pulls, now: NOW,
  }), []);
});
