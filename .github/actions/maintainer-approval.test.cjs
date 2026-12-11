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
  const calls = { statuses: [], reads: 0, repaired: [] };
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
      createCommitStatus: async (args) => { calls.statuses.push(args); return { data: { id: calls.statuses.length } }; },
      // Like GitHub, the latest status per context, newest first and paged;
      // `state.statuses` holds statuses from earlier runs, newest first.
      getCombinedStatusForRef: async ({ ref, per_page, page }) => {
        const latest = new Map();
        for (const status of [...calls.statuses].reverse().concat(state.statuses || [])) {
          if ((status.sha || ref) === ref && !latest.has(status.context)) latest.set(status.context, status);
        }
        return { data: { statuses: [...latest.values()].slice((page - 1) * per_page, page * per_page) } };
      },
    },
    checks: {
      listForRef: async ({ ref, check_name }) => ({ data: { check_runs: (state.legacy || [])
        .filter((run) => run.head_sha === ref && run.name === check_name) } }),
      update: async (args) => { calls.repaired.push(args); return { data: {} }; },
    },
  };
  const github = { rest, paginate: async (method, args) => (await method(args)).data };
  return { github, calls };
}

const context = { repo: { owner: "o", repo: "r" }, serverUrl: "https://github.com", runId: 1 };
const core = { info() {} };
// GitHub counts only the latest status for a context.
const final = (calls) => calls.statuses.at(-1);
const states = (calls) => calls.statuses.map((status) => status.state);

test("publishHead publishes a pending status, then the decision, on the head commit", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.equal(result.conclusion, "failure");
  assert.deepEqual(states(calls), ["pending", "failure"]);
  for (const status of calls.statuses) {
    assert.equal(status.sha, HEAD);
    assert.equal(status.context, gate.CONTEXT);
    assert.match(status.target_url, /^https:\/\/github\.com\/o\/r\/actions\/runs\/1#/);
    assert.ok(status.description.length <= 140);
  }
});

const RUN = "https://github.com/o/r/actions/runs/1";
const urls = (calls) => calls.statuses.map((status) => status.target_url);
const submitted = (login, state, at, id) => ({ ...review(login, state), submitted_at: at, id });

test("statuses record the newest review read, or which incomplete attempt they are", async () => {
  const reviews = [submitted("alice", "COMMENTED", "2026-12-06T05:30:00Z", 21),
    submitted("Copilot", "COMMENTED", "2026-12-06T05:40:00Z", 23), review("bob", "PENDING"),
    submitted("alice", "APPROVED", "2026-12-06T05:40:00Z", 22)];
  const approved = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD, reviews }] });
  await gate.publishHead({ github: approved.github, context, core, headSha: HEAD });
  assert.deepEqual(urls(approved.calls),
    [`${RUN}#incomplete=1`, `${RUN}#reviews-through=2026-12-06T05:40:00.000Z&read=22,23`]);

  const unreviewed = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  await gate.publishHead({ github: unreviewed.github, context, core, headSha: HEAD });
  assert.equal(final(unreviewed.calls).target_url, `${RUN}#reviews-through=none`);

  // Consecutive incomplete attempts count up; a completed decision resets them.
  const failing = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    statuses: [{ context: "other", target_url: `${RUN}#incomplete=4` },
      { context: gate.CONTEXT, target_url: `${RUN}#incomplete=2` }],
    onRead: () => { throw new Error("API unavailable"); } });
  await assert.rejects(gate.publishHead({ github: failing.github, context, core, headSha: HEAD }), /API unavailable/);
  assert.deepEqual(urls(failing.calls), [`${RUN}#incomplete=3`, `${RUN}#incomplete=3`]);
  await assert.rejects(gate.publishHead({ github: failing.github, context, core, headSha: HEAD }), /API unavailable/);
  assert.equal(final(failing.calls).target_url, `${RUN}#incomplete=4`);

  // The count survives other contexts pushing this one onto a later page.
  const others = Array.from({ length: 100 }, (_, i) => ({ context: `other-${i}`, target_url: RUN }));
  const paged = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    statuses: [...others, { context: gate.CONTEXT, target_url: `${RUN}#incomplete=5` }] });
  await gate.publishHead({ github: paged.github, context, core, headSha: HEAD });
  assert.equal(paged.calls.statuses[0].target_url, `${RUN}#incomplete=6`);

  const reset = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    statuses: [{ context: gate.CONTEXT, target_url: `${RUN}#reviews-through=none` }] });
  await gate.publishHead({ github: reset.github, context, core, headSha: HEAD });
  assert.equal(reset.calls.statuses[0].target_url, `${RUN}#incomplete=1`);
});

test("an unreadable attempt count still fails closed as a first incomplete attempt", async () => {
  const unreadable = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  unreadable.github.rest.repos.getCombinedStatusForRef = async () => { throw new Error("statuses unreadable"); };
  const warnings = [];
  await gate.publishHead({ github: unreadable.github, context, core: { info() {}, warning: (m) => warnings.push(m) },
    headSha: HEAD });
  assert.deepEqual(states(unreadable.calls), ["pending", "failure"]);
  assert.equal(unreadable.calls.statuses[0].target_url, `${RUN}#incomplete=1`);
  assert.match(warnings[0], /statuses unreadable/);
});

test("publishHead succeeds on a current-head Maintainer approval and ignores other heads", async () => {
  const { github, calls } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] },
    { number: 8, author: "carol", head: OLD },
  ] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.deepEqual([result.conclusion, result.numbers], ["success", [7]]);
  assert.equal(final(calls).state, "success");
});

test("every open PR sharing the head must pass, whichever PR triggered the run", async () => {
  const { github, calls } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] },
    { number: 8, author: "dave", head: HEAD },
  ] });
  const result = await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.deepEqual([result.conclusion, result.numbers], ["failure", [7, 8]]);
  assert.match(final(calls).description, /#8: PR author dave is not a Maintainer/);
  assert.ok(final(calls).description.length <= 140);
});

test("a review landing mid-evaluation is settled from the newer snapshot", async () => {
  const pr7 = { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] };
  const state = { prs: [pr7], onRead: (n) => {
    if (n === 2) pr7.reviews = [review("alice", "APPROVED"), review("bob", "CHANGES_REQUESTED")];
  } };
  const { github, calls } = fakeGithub(state);
  assert.equal((await gate.publishHead({ github, context, core, headSha: HEAD })).conclusion, "failure");
  assert.deepEqual(states(calls), ["pending", "failure"]);
  assert.match(final(calls).description, /bob/);
});

test("publishHead gives up rather than settling while reviews keep changing", async () => {
  const pr7 = { number: 7, author: "carol", head: HEAD, reviews: [] };
  const { github, calls } = fakeGithub({ prs: [pr7], onRead: (n) => { pr7.reviews = [review("dave", "APPROVED", HEAD + n)]; } });
  await assert.rejects(gate.publishHead({ github, context, core, headSha: HEAD }), /kept changing/);
  assert.deepEqual(states(calls), ["pending", "failure"]);
  assert.match(final(calls).description, /kept changing/);
});

test("an evaluation error publishes a failure over any earlier success and rethrows", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    onRead: () => { throw new Error("API unavailable"); } });
  await assert.rejects(gate.publishHead({ github, context, core, headSha: HEAD }), /API unavailable/);
  assert.deepEqual(states(calls), ["pending", "failure"]);
});

test("the original evaluation error surfaces even when failing closed also fails", async () => {
  const { github } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }],
    onRead: () => { throw new Error("API unavailable"); } });
  const create = github.rest.repos.createCommitStatus;
  github.rest.repos.createCommitStatus = async (args) => {
    if (args.state === "failure") throw new Error("statuses down");
    return create(args);
  };
  const warnings = [];
  await assert.rejects(gate.publishHead({ github, context, core: { info() {}, warning: (m) => warnings.push(m) },
    headSha: HEAD }), /API unavailable/);
  assert.match(warnings[0], /statuses down/);
});

test("a final write whose response is lost is superseded by a failure before rethrowing", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD,
    reviews: [review("alice", "APPROVED")] }] });
  const create = github.rest.repos.createCommitStatus;
  github.rest.repos.createCommitStatus = async (args) => {
    const result = await create(args);
    if (args.state === "success") throw new Error("response lost after write");
    return result;
  };
  await assert.rejects(gate.publishHead({ github, context, core, headSha: HEAD }), /response lost/);
  assert.deepEqual(states(calls), ["pending", "success", "failure"]);
  assert.match(final(calls).description, /could not be confirmed/);
  assert.equal(final(calls).target_url, `${RUN}#incomplete=1`);
});

const legacyRun = (id, overrides = {}) => ({
  id, name: gate.CONTEXT, head_sha: HEAD, app: { slug: "github-actions" }, status: "completed",
  conclusion: "failure", details_url: "https://github.com/o/r/actions/runs/5", ...overrides,
});

test("legacy maintainer-approval check runs on the head take the published decision", async () => {
  const legacy = [legacyRun(1), legacyRun(2, { status: "in_progress", conclusion: null }),
    legacyRun(3, { app: { slug: "other" } })];
  const approved = fakeGithub({ legacy, prs: [{ number: 7, author: "carol", head: HEAD,
    reviews: [review("alice", "APPROVED")] }] });
  await gate.publishHead({ github: approved.github, context, core, headSha: HEAD });
  assert.deepEqual(approved.calls.repaired.map((r) => [r.check_run_id, r.conclusion]), [[1, "success"], [2, "success"]]);

  const blocked = fakeGithub({ legacy, prs: [{ number: 7, author: "carol", head: HEAD }] });
  blocked.github.rest.checks.listForRef = async () => { throw new Error("forbidden"); };
  const warnings = [];
  const result = await gate.publishHead({ github: blocked.github, context,
    core: { info() {}, warning: (m) => warnings.push(m) }, headSha: HEAD });
  assert.equal(result.conclusion, "failure");
  assert.equal(final(blocked.calls).state, "failure");
  assert.match(warnings[0], /legacy maintainer-approval/);
});

test("a change request during legacy repair blocks success", async () => {
  const pr7 = { number: 7, author: "carol", head: HEAD, reviews: [review("alice", "APPROVED")] };
  const { github, calls } = fakeGithub({ legacy: [legacyRun(1)], prs: [pr7] });
  const update = github.rest.checks.update;
  github.rest.checks.update = async (args) => {
    assert.deepEqual(states(calls), ["pending"]);
    pr7.reviews.push(review("bob", "CHANGES_REQUESTED"));
    return update(args);
  };
  await gate.publishHead({ github, context, core, headSha: HEAD });
  assert.deepEqual(states(calls), ["pending", "failure"]);
  assert.match(final(calls).description, /Changes requested by Maintainer\(s\): bob/);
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

test("rollout dispatch from main resolves all open dev heads without individual PR inputs", async () => {
  const { github } = fakeGithub({ prs: [
    { number: 7, author: "carol", head: OLD }, { number: 8, author: "dave", head: HEAD },
    { number: 9, author: "erin", head: OLD },
  ] });
  const dispatch = (ref, inputs) => ({ ...context, eventName: "workflow_dispatch", ref, payload: { inputs } });
  assert.deepEqual(await gate.resolveHeads({ github,
    context: dispatch("refs/heads/main", { all_open: "true" }) }), [HEAD, OLD]);
  for (const [ref, inputs] of [
    ["refs/heads/dev", { all_open: "true" }],
    ["refs/heads/main", { all_open: "true", pull_request_number: "7" }],
  ]) {
    await assert.rejects(gate.resolveHeads({ github, context: dispatch(ref, inputs) }), /all-open refresh/);
  }
});

test("a head no open PR uses any more fails rather than keeping an earlier success", async () => {
  const { github, calls } = fakeGithub({ prs: [{ number: 8, author: "carol", head: OLD }] });
  assert.equal(await gate.publishHead({ github, context, core, headSha: HEAD }), null);
  assert.deepEqual(states(calls), ["pending", "failure"]);
  assert.match(final(calls).description, /No open dev pull request/);
  assert.equal(final(calls).target_url, `${RUN}#reviews-through=none`);
  await assert.rejects(gate.publishHead({ github, context, core, headSha: "not-a-sha" }), /Invalid head/);
});

test("legacy check-run repair reads every page of check runs", async () => {
  const { repairLegacyCheckRuns } = require("./legacy-check-runs.cjs");
  const runs = Array.from({ length: 230 }, (_, i) => legacyRun(i + 1, i === 229
    ? { status: "completed", conclusion: "failure" } : { status: "completed", conclusion: "success" }));
  const pages = [];
  const updated = [];
  let invoked = 0;
  const github = { rest: { checks: {
    listForRef: async ({ per_page, page }) => {
      pages.push(page);
      return { data: { total_count: runs.length, check_runs: runs.slice((page - 1) * per_page, page * per_page) } };
    },
    update: async (args) => { updated.push(args.check_run_id); return { data: {} }; },
  } } };
  const repaired = await repairLegacyCheckRuns({ github, context, core, sha: HEAD, name: "maintainer-approval",
    ok: true, summary: "ok", invoke: (op) => { invoked += 1; return op(); } });
  assert.deepEqual(pages, [1, 2, 3]);
  assert.deepEqual(updated, [230]);
  assert.equal(repaired, 1);
  assert.equal(invoked, 4);
});

test("a scheduled run catches up only collaborator heads with a review newer than their status", async () => {
  const OTHER = "c".repeat(40);
  const NEW = "d".repeat(40);
  const node = (head, reviews, statusAt, oid = head, authorAssociation = "COLLABORATOR") => ({
    headRefOid: head,
    authorAssociation,
    reviews: { nodes: reviews.map((submittedAt) => ({ submittedAt })) },
    commits: { nodes: [{ commit: { oid, status: statusAt === undefined ? null :
      { context: statusAt && { createdAt: statusAt } } } }] },
  });
  const pages = [
    { pageInfo: { hasNextPage: true, endCursor: "p2" }, nodes: [
      // Copilot reviewed after the last evaluation (its own signal was held).
      node(HEAD, ["2026-12-06T05:00:00Z", "2026-12-06T05:56:17Z"], "2026-12-06T05:40:00Z", HEAD, "OWNER"),
      // An outsider's PR is never caught up, even when stale.
      node("f".repeat(40), ["2026-12-06T07:00:00Z"], "2026-12-06T05:00:00Z", "f".repeat(40), "NONE"),
      node("0".repeat(40), [], undefined, "0".repeat(40), "CONTRIBUTOR"),
      // Already evaluated after its newest review; an unsubmitted review is ignored.
      node(OLD, ["2026-12-06T05:00:00Z", null], "2026-12-06T05:10:00Z"),
    ] },
    { pageInfo: { hasNextPage: false, endCursor: null }, nodes: [
      node(OTHER, [], undefined),                     // never evaluated
      node(NEW, [], null),                            // no maintainer-approval status yet
      node(HEAD, [], "2026-12-06T06:00:00Z"),         // shares a selected head
      node("e".repeat(40), ["2026-12-06T07:00:00Z"], "2026-12-06T05:00:00Z", OLD), // head moved
    ] },
  ];
  const queries = [];
  const github = { graphql: async (query, vars) => {
    queries.push(vars);
    assert.match(query, /context\(name: "maintainer-approval"\)/);
    return { repository: { pullRequests: pages[queries.length - 1] } };
  } };
  const schedule = { ...context, eventName: "schedule", payload: {} };
  assert.deepEqual(await gate.resolveHeads({ github, context: schedule }), [HEAD, OTHER, NEW].sort());
  assert.deepEqual(queries, [
    { owner: "o", repo: "r", base: "dev", cursor: null },
    { owner: "o", repo: "r", base: "dev", cursor: "p2" },
  ]);
});

test("catch-up re-reads reviews missed by the last read and retries incomplete statuses with backoff", async () => {
  const now = Date.parse("2026-12-06T12:00:00Z");
  const minutesAgo = (m) => new Date(now - m * 60000).toISOString();
  const sha = (n) => n.toString(16).repeat(40);
  const node = (head, reviews, createdAt, fragment) => ({
    headRefOid: head, authorAssociation: "COLLABORATOR",
    reviews: { nodes: reviews.map((review) => Array.isArray(review) ?
      { submittedAt: review[0], databaseId: review[1] } : { submittedAt: review, databaseId: 1 }) },
    commits: { nodes: [{ commit: { oid: head, status: { context: { createdAt,
      targetUrl: `${RUN}${fragment === undefined ? "" : "#" + fragment}` } } } }] },
  });
  const nodes = [
    // Landed after the final read but before the final write.
    node(sha(1), [minutesAgo(31)], minutesAgo(30), `reviews-through=${minutesAgo(32)}&read=1`),
    node(sha(2), [minutesAgo(32)], minutesAgo(30), `reviews-through=${minutesAgo(32)}&read=1`),
    node(sha(3), [minutesAgo(32)], minutesAgo(30), "reviews-through=none"),
    // Submitted in the same second as a review that was read, but not read itself.
    // Review IDs exceed 32 bits; GraphQL returns fullDatabaseId as a string.
    node(sha(12), [[minutesAgo(32), "6209732912"], [minutesAgo(32), "6209732913"]], minutesAgo(30),
      `reviews-through=${minutesAgo(32)}&read=6209732912`),
    node(sha(13), [[minutesAgo(32), "6209732912"], [minutesAgo(32), "6209732913"]], minutesAgo(30),
      `reviews-through=${minutesAgo(32)}&read=6209732912,6209732913`),
    // A killed job's pending status, or an error's failure: 10, 20, 40... minutes apart.
    node(sha(4), [], minutesAgo(10), "incomplete=1"),
    node(sha(5), [], minutesAgo(9), "incomplete=1"),
    node(sha(6), [], minutesAgo(39), "incomplete=3"),
    node(sha(7), [], minutesAgo(40), "incomplete=3"),
    // Retries stop after the sixth attempt, but a newer review still selects.
    node(sha(8), [], minutesAgo(1000), "incomplete=6"),
    node(sha(9), [minutesAgo(5)], minutesAgo(1000), "incomplete=6"),
    // Statuses published before the markers fall back to their own time.
    node(sha(10), [minutesAgo(31)], minutesAgo(30)),
    node(sha(11), [minutesAgo(29)], minutesAgo(30)),
  ];
  const github = { graphql: async (query) => {
    assert.match(query, /createdAt targetUrl/);
    assert.match(query, /databaseId: fullDatabaseId/);
    return { repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes } } };
  } };
  assert.deepEqual(await gate.staleHeads({ github, context, now }),
    [sha(1), sha(3), sha(4), sha(7), sha(9), sha(11), sha(12)].sort());
});

test("a signal run also catches up heads with unread reviews, and survives a failed catch-up", async () => {
  const STALE = "c".repeat(40);
  const { github } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  const signal = { ...context, eventName: "workflow_run", payload: { workflow_run: {
    path: require("./pr-signal.cjs").SIGNAL_PATH, head_sha: HEAD, pull_requests: [{ number: 7 }],
  } } };
  // One catch-up query per signal run, started before the signal's own PR reads.
  const order = [];
  const get = github.rest.pulls.get;
  github.rest.pulls.get = async (args) => { order.push("get"); return get(args); };
  github.graphql = async () => (order.push("graphql"), { repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes: [{
    headRefOid: STALE, authorAssociation: "COLLABORATOR",
    reviews: { nodes: [{ submittedAt: "2026-12-06T12:00:00Z", databaseId: "6210500205" }] },
    commits: { nodes: [{ commit: { oid: STALE, status: { context: { createdAt: "2026-12-06T11:50:00Z",
      targetUrl: `${RUN}#reviews-through=2026-12-06T11:40:00.000Z&read=6210400000` } } } }] },
  }] } } });
  assert.deepEqual(await gate.resolveHeads({ github, context: signal, core }), [HEAD, STALE]);
  assert.deepEqual(order, ["graphql", "get"]);

  github.graphql = async () => { throw new Error("GraphQL rate limited"); };
  const warnings = [];
  assert.deepEqual(await gate.resolveHeads({ github, context: signal,
    core: { info() {}, warning: (m) => warnings.push(m) } }), [HEAD]);
  assert.match(warnings[0], /GraphQL rate limited/);

  // An explicit dispatch keeps its single-PR selection.
  const dispatch = { ...context, eventName: "workflow_dispatch", payload: { inputs: { pull_request_number: "7" } } };
  let queried = false;
  github.graphql = async () => { queried = true; return {}; };
  assert.deepEqual(await gate.resolveHeads({ github, context: dispatch, core }), [HEAD]);
  assert.equal(queried, false);
});

test("a completed CI workflow_run catches up stale heads without re-running clean PRs", async () => {
  const STALE = "c".repeat(40);
  const { github } = fakeGithub({ prs: [{ number: 7, author: "carol", head: HEAD }] });
  let restCalled = false;
  github.rest.pulls.get = async () => { restCalled = true; throw new Error("should not call pulls.get"); };
  const ciEvent = { ...context, eventName: "workflow_run", payload: { workflow_run: {
    path: gate.CI_PATH, head_sha: HEAD, pull_requests: [{ number: 7 }],
  } } };
  github.graphql = async () => ({ repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes: [{
    headRefOid: STALE, authorAssociation: "OWNER",
    reviews: { nodes: [{ submittedAt: "2026-12-11T05:00:00Z", databaseId: "6290000001" }] },
    commits: { nodes: [{ commit: { oid: STALE, status: { context: { createdAt: "2026-12-11T04:55:00Z",
      targetUrl: `${RUN}#reviews-through=none` } } } }] },
  }] } } });
  assert.deepEqual(await gate.resolveHeads({ github, context: ciEvent, core }), [STALE]);
  assert.equal(restCalled, false);

  // Unknown workflow_run paths still fail closed.
  const bogus = { ...context, eventName: "workflow_run", payload: { workflow_run: {
    path: ".github/workflows/other.yml", head_sha: HEAD, pull_requests: [{ number: 7 }],
  } } };
  await assert.rejects(gate.resolveHeads({ github, context: bogus, core }), /Unexpected triggering workflow/);
});

test("repository_dispatch catches up a webhook-signalled PR or all stale heads and rejects invalid payloads", async () => {
  const STALE = "c".repeat(40);
  const { github } = fakeGithub({ prs: [{ number: 7, author: "alice", head: HEAD }] });
  github.graphql = async () => ({ repository: { pullRequests: { pageInfo: { hasNextPage: false }, nodes: [{
    headRefOid: STALE, authorAssociation: "OWNER",
    reviews: { nodes: [{ submittedAt: "2026-12-11T05:00:00Z", databaseId: "6290000001" }] },
    commits: { nodes: [{ commit: { oid: STALE, status: { context: { createdAt: "2026-12-11T04:55:00Z",
      targetUrl: `${RUN}#reviews-through=none` } } } }] },
  }] } } });

  const targeted = { ...context, eventName: "repository_dispatch", payload: {
    action: gate.REVIEW_DISPATCH_EVENT, client_payload: { pull_request_number: 7 },
  } };
  assert.deepEqual(await gate.resolveHeads({ github, context: targeted, core }), [HEAD, STALE]);

  const broad = { ...context, eventName: "repository_dispatch", payload: {
    action: gate.REVIEW_DISPATCH_EVENT, client_payload: {},
  } };
  assert.deepEqual(await gate.resolveHeads({ github, context: broad, core }), [STALE]);

  const badAction = { ...context, eventName: "repository_dispatch", payload: { action: "other" } };
  await assert.rejects(gate.resolveHeads({ github, context: badAction, core }), /Unexpected repository_dispatch/);

  const badNumber = { ...context, eventName: "repository_dispatch", payload: {
    action: gate.REVIEW_DISPATCH_EVENT, client_payload: { pull_request_number: "abc" },
  } };
  await assert.rejects(gate.resolveHeads({ github, context: badNumber, core }), /Invalid pull request number/);
});
