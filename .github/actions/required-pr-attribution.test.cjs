const { test } = require("node:test");
const assert = require("node:assert/strict");
const gate = require("./required-pr-attribution.cjs");

const { marker, context, pr, paged, countRequests, core, headFixture, statusApi } =
  require("./source-attribution-test-fixture.cjs");

test("public source and workflow forms use the existing envelope", () => {
  assert.equal(gate.validate(marker), null);
  const token = Buffer.concat([Buffer.from("AWI1"), Buffer.alloc(28)]).toString("base64");
  assert.equal(gate.validate(marker.replace(" -->", ` root=other-handle enc=${token} -->`)), null);
  assert.equal(gate.validate("<!-- agent-worktrees:source workflow=purge-consumed-changefiles run=123 -->"), null);
  assert.equal(gate.validate("<!-- agent-worktrees:source workflow=maintenance -->"), null);
  assert.equal(gate.validate("The agent-worktrees:source format is documented.\n" + marker), null);
  assert.equal(gate.validate("Example: `" + marker + "`\n" + marker), null);
  assert.equal(gate.validate("Example: ``" + marker + "``\n" + marker), null);
});

test("compound public handles and legacy handles share the existing strict grammar", () => {
  const token = Buffer.concat([Buffer.from("AWI1"), Buffer.alloc(28)]).toString("base64");
  for (const handle of ["quiet-widget", "quiet-widget-a1b2", "quiet-dead-beef",
                         "a".repeat(24) + "-" + "b".repeat(24) + "-c3d4"]) {
    assert.equal(gate.validate(
      `<!-- agent-worktrees:source codename=${handle} root=steady-bracket-c3d4 enc=${token} -->`,
    ), null);
  }
  assert.ok(gate.validate(
    "<!-- agent-worktrees:source codename=quiet-widget-a1b2 short_id=a1b2 -->",
  ));
});

test("malformed, duplicate, raw and quoted forms fail without reflecting their values", () => {
  for (const body of [
    "", null, "Authored description", `${marker}\n${marker}`,
    marker.replace("codename=clear-compass", "codename=Bad-Handle"),
    marker.replace(" -->", " codename=secret-value -->"),
    marker.replace(" -->", " machine=secret-machine -->"),
    marker.replace(" -->", " workflow=mixed-origin -->"),
    marker.replace(" -->", " enc=secret-value -->"),
    marker.replace(" -->", " root=private/value -->"),
    "```text\n" + marker + "\n```", "~~~\n" + marker + "\n~~~",
    "prefix " + marker, "    " + marker,
    "<!-- agent-worktrees:source workflow=origin run=not-numeric -->",
    "<!-- agent-worktrees:source codename=clear-compass",
  ]) {
    const error = gate.validate(body);
    assert.equal(typeof error, "string");
    assert.ok(!error.includes("secret-value") && !error.includes("secret-machine"));
  }
});

test("unsupported description types and sizes have distinct actionable diagnostics", () => {
  assert.match(gate.validate({}), /description must be text/);
  assert.match(gate.validate("x".repeat(65537)), /65,536-character limit; shorten/);
  assert.equal(gate.validate(marker + "\n" + "x".repeat(65536 - marker.length - 1)), null);
});

test("silent approvals emit no attribution diagnostic", async () => {
  for (const value of [
    pr("", [{ name: "attribution-exempt" }]),
    pr(marker),
  ]) {
    const output = core();
    await gate.enforce({
      context, core: output,
      github: {
        paginate: paged(async () => [{ ...value, number: 1 }]),
        rest: { repos: { listPullRequestsAssociatedWithCommit() {} },
          pulls: { list() {}, get: async () => ({ data: value }) } },
      },
    });
    assert.deepEqual(output.messages, []);
  }
});

test("Markdown container fences cannot turn examples into source metadata", () => {
  const native = "<!-- gh-aw-workflow-id: maintenance -->";
  for (const example of [
    "- ```html\n  SOURCE\n  ```",
    "1. ~~~html\n   SOURCE\n   ~~~",
    "- outer\n  - ```html\n    SOURCE\n    ```",
    "> - ```html\n>   SOURCE\n>   ```",
    "- ```html\n  SOURCE\n  ````",
    "- ```html\n  SOURCE",
  ]) {
    for (const source of [marker, native]) {
      const body = example.replace("SOURCE", source);
      assert.ok(gate.validate(body), "an example alone must fail");
      if (example.endsWith("```") || example.endsWith("~~~") || example.endsWith("````")) {
        assert.equal(gate.validate(body + "\n\n" + source), null,
                     "a real source after a closed example must pass");
      }
    }
  }
  assert.equal(gate.validate("```not `a valid opener`\n" + marker), null);
  assert.ok(gate.validate("- ```html\n  " + marker + "\n  ```\n" + native) === null);
});

test("multiline code spans hide examples without changing actual comment fields", () => {
  const native = "<!-- gh-aw-workflow-id: maintenance -->";
  for (const source of [marker, native]) {
    for (const ticks of ["`", "``", "````"]) {
      const example = "Example: " + ticks + "\n" + source + "\nend" + ticks;
      assert.ok(gate.validate(example));
      assert.equal(gate.validate(example + "\n\n" + source), null);
    }
    assert.ok(gate.validate("Example: `\n" + source + "\n`"));
    assert.ok(gate.validate("Example: ``\n" + source + "\n``"));
    assert.equal(gate.validate("Unmatched ` example\n\n" + source + "\n\n`"), null);
  }
  assert.ok(gate.validate(marker.replace(" -->", " `machine=raw` -->")));
  assert.ok(gate.validate(marker.replace("codename=clear-compass", "codename=`clear-compass`")));
  assert.ok(gate.validate(marker + "\n<!-- gh-aw-workflow-id: `maintenance` -->"));
  assert.ok(gate.validate("<!-- documented example\n" + marker + "\n-->"));
  assert.equal(gate.validate("<!-- documented example\n" + marker + "\n-->\n\n" + marker), null);
});

test("list continuation and quoted containers retain their rendered code boundaries", () => {
  const native = "<!-- gh-aw-workflow-id: maintenance -->";
  for (const source of [marker, native]) {
    for (const body of [
      "- Example\n    ```html\n  SOURCE\n    ```",
      "1. Example\n     ~~~html\n   SOURCE\n     ~~~",
      "- Outer\n  - Example\n      ```html\n    SOURCE\n      ```",
      "> - Example\n>     ```html\n>   SOURCE\n>     ```",
    ]) {
      const example = body.replace("SOURCE", source);
      assert.ok(gate.validate(example));
      assert.equal(gate.validate(example + "\n\n" + source), null);
    }
    assert.ok(gate.validate("\\<!-- example -->\n\n\\" + source));
    assert.equal(gate.validate("\\" + source + "\n\n" + source), null);
  }
});

test("HTML containers cannot conceal duplicate, conflicting or raw source comments", () => {
  const native = "<!-- gh-aw-workflow-id: maintenance -->";
  for (const tag of ["div", "details", "template"]) {
    const wrap = (source) => `<${tag}>\n${source}\n</${tag}>`;
    assert.equal(gate.validate(wrap(marker)), null);
    assert.ok(gate.validate(wrap(marker) + "\n\n" + marker));
    assert.ok(gate.validate(wrap(native) + "\n\n" + marker));
    assert.ok(gate.validate(wrap(marker.replace(" -->", " machine=private-source -->"))));
    assert.ok(gate.validate(wrap("`\n" + marker + "\n`") + "\n\n" + marker));
  }
  for (const example of [
    `<div title="${marker}"></div>`,
    `<script>\n${marker}\n</script>`,
    `<svg>\n<![CDATA[\n${marker}\n]]>\n</svg>`,
    `<blockquote><template>\n${marker}\n</template></blockquote>`,
    `<pre>\n${marker}\n</pre>`,
    "<!-- documented example\n" + marker + "\n-->",
  ]) {
    assert.ok(gate.validate(example));
    assert.equal(gate.validate(example + "\n\n" + marker), null);
  }
});

test("indented or container-prefixed fence content cannot close another fence", () => {
  for (const body of [
    "```html\n    ```\n" + marker + "\n```",
    "~~~html\n    ~~~\n" + marker + "\n~~~",
    "```html\n> ```\n" + marker + "\n```",
    "```html\n- ```\n" + marker + "\n```",
    "- ```html\n      ```\n  " + marker + "\n  ```",
    "> ```html\n>     ```\n> " + marker + "\n> ```",
  ]) {
    assert.ok(gate.validate(body));
    assert.equal(gate.validate(body + "\n\n" + marker), null);
  }
  assert.equal(gate.validate("    ```not a fence\n\n" + marker), null);
});

test("quoted and indented examples neither satisfy nor conflict with standalone metadata", () => {
  const native = "<!-- gh-aw-workflow-id: maintenance -->";
  for (const example of [
    "> " + marker, "> > " + marker, "   > " + native,
    "    " + marker, "\t" + native,
    "> Example\n>\n> " + marker + "\n> " + native,
  ]) {
    assert.ok(gate.validate(example));
    assert.equal(gate.validate(example + "\n\n" + marker), null);
    assert.equal(gate.validate(example + "\n\n" + native), null);
  }
});

test("current description is reread and body-only repairs change the verdict", async () => {
  let current = pr("");
  const github = {
    paginate: paged(async () => [{ ...current, number: 1 }]),
    rest: { repos: { listPullRequestsAssociatedWithCommit() {} },
      pulls: { list() {}, get: async () => ({ data: current }) } },
  };
  const failed = core();
  await gate.enforce({ github, context, core: failed });
  assert.ok(failed.messages.join("\n").includes("attribution-prepare --body-file"));
  assert.ok(failed.messages.join("\n").includes("```text"));
  assert.ok(!failed.messages.join("\n").includes("attribution-exempt"));
  current = pr(marker);
  const passed = core();
  await gate.enforce({ github, context, core: passed });
  assert.deepEqual(passed.messages, []);
  current = pr("", [{ name: "attribution-exempt" }]);
  assert.equal(gate.decision(current), null);
  current.labels = [];
  assert.ok(gate.decision(current));
});

const SUPERSEDED = "Source metadata changed or could not be verified; this result is superseded.";
const decided = (created) => created.filter((status) => status.state !== "pending");

test("scoped refresh publishes pending then the decision as commit statuses on the PR head", async () => {
  const values = [{ ...pr(marker), number: 1 }, { ...pr(marker), number: 2, head: { sha: "other-head" } }];
  const { github, created } = headFixture(values);
  const paginate = github.paginate;
  github.paginate = paged(async (method, options) => {
    assert.notEqual(method, github.rest.pulls.list, "normal scoped repair never starts a global PR census");
    return paginate(method, options);
  });
  await gate.backfill({ github, context, core: core(), pullRequest: "1" });
  assert.deepEqual(created.map((status) => status.state), ["pending", "success"]);
  for (const status of created) {
    assert.equal(status.context, "source-attribution");
    assert.equal(status.sha, "head");
    assert.equal(status.target_url, "https://github.com/owner/repo/actions/runs/123");
    assert.ok(status.description.length <= 140);
  }
});

test("scoped refresh preserves current invalid metadata and same-head collision failures", async () => {
  for (const peer of [false, true]) {
    const values = [{ ...pr(peer ? marker : ""), number: 1 }];
    if (peer) values.push({ ...pr(marker), number: 2 });
    const { github, created } = headFixture(values);
    await gate.backfill({ github, context, core: core(), pause: async () => {} });
    await gate.backfill({ github, context, core: core(), pullRequest: 1 });
    assert.ok(decided(created).every((status) => status.state === "failure"));
    assert.ok(decided(created).every((status) => status.description.length <= 140));
    assert.match(created.at(-1).description, peer ? /Multiple open dev/ : /Missing source attribution/);
  }
});

test("scoped writes fail closed on metadata races, unknown write outcomes and exhausted budgets", async () => {
  for (const stage of ["before", "complete", "head", "unknown", "budget"]) {
    const values = [{ ...pr(marker), number: 1 }];
    const { github, created } = headFixture(values);
    await gate.backfill({ github, context, core: core(), pause: async () => {} });
    const start = created.length;
    let changed = false;
    const create = github.rest.repos.createCommitStatus;
    const paginate = github.paginate;
    let snapshots = 0;
    github.paginate = paged(async (method, options) => {
      if (method === github.rest.repos.listPullRequestsAssociatedWithCommit &&
          ++snapshots === 2 && stage === "before") values[0].body = "";
      return paginate(method, options);
    });
    github.rest.repos.createCommitStatus = async (status) => {
      const result = await create(status);
      if (!changed && status.state === "success" && ["complete", "head", "unknown"].includes(stage)) {
        changed = true;
        if (stage === "unknown") throw new Error("response lost after write");
        if (stage === "head") values[0].head = { sha: "moved-head" };
        else values.push({ ...pr(marker), number: 2 });
      }
      return result;
    };
    await assert.rejects(gate.backfill({
      github, context, core: core(), pullRequest: 1, ...(stage === "budget" ? { requestLimit: 6 } : {}),
    }), /metadata changed|response lost|request budget/);
    assert.equal(created.at(-1).state, "failure");
    assert.equal(created.at(-1).description, SUPERSEDED);
    if (["before", "budget"].includes(stage)) {
      assert.ok(created.slice(start).every((status) => status.state !== "success"));
    }
    assert.ok(created.every((status) => status.sha === "head"));
  }
});

test("scoped refresh revalidates metadata after the status read-back", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values);
  const list = github.rest.repos.listCommitStatusesForRef;
  github.rest.repos.listCommitStatusesForRef = async (options) => {
    const result = await list(options);
    // A same-head peer joins while the read-back is in flight.
    if (!values.some((value) => value.number === 2)) values.push({ ...pr(marker), number: 2 });
    return result;
  };
  await assert.rejects(gate.backfill({ github, context, core: core(), pullRequest: 1 }), /metadata changed/);
  assert.equal(created.at(-1).state, "failure");
  assert.equal(created.at(-1).description, SUPERSEDED);
});

const legacyRun = (id, overrides = {}) => ({
  id, name: "source-attribution", head_sha: "head", app: { slug: "github-actions" },
  status: "completed", conclusion: "failure", details_url: "https://github.com/owner/repo/actions/runs/9",
  ...overrides,
});

test("scoped refresh completes legacy source-attribution check runs with the same decision", async () => {
  const legacy = [
    legacyRun(1),
    legacyRun(2, { status: "in_progress", conclusion: null, details_url: "https://github.com/owner/repo/runs/2" }),
    legacyRun(3, { conclusion: "success" }),
    legacyRun(4, { app: { slug: "another-app" } }),
    legacyRun(5, { details_url: "https://github.com/owner/repo/actions/runs/9/job/7" }),
  ];
  const { github, created, repaired } = headFixture([{ ...pr(marker), number: 1 }], legacy);
  await gate.backfill({ github, context, core: core(), pullRequest: 1 });
  assert.equal(created.at(-1).state, "success");
  assert.deepEqual(repaired.map((update) => [update.check_run_id, update.status, update.conclusion]),
    [[1, "completed", "success"], [2, "completed", "success"]]);
  assert.equal(repaired[0].output.summary, created.at(-1).description);
});

test("a same-head peer joining during legacy repair does not get a green source status", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values, [legacyRun(1)]);
  const update = github.rest.checks.update;
  github.rest.checks.update = async (args) => {
    assert.equal(created.at(-1).state, "pending");
    values.push({ ...pr(marker), number: 2 });
    return update(args);
  };
  await assert.rejects(gate.backfill({ github, context, core: core(), pullRequest: 1 }), /metadata changed/);
  assert.deepEqual(created.map((status) => status.state), ["pending", "failure"]);
  assert.equal(created.at(-1).description, SUPERSEDED);
});

test("legacy repair never upgrades a failure and its errors keep the failure status", async () => {
  const legacy = [legacyRun(1), legacyRun(2, { status: "queued", conclusion: null })];
  const failed = headFixture([{ ...pr(""), number: 1 }], legacy);
  await gate.backfill({ github: failed.github, context, core: core(), pullRequest: 1 });
  assert.equal(failed.created.at(-1).state, "failure");
  assert.deepEqual(failed.repaired.map((update) => [update.check_run_id, update.conclusion]), [[2, "failure"]]);

  const broken = headFixture([{ ...pr(""), number: 1 }], legacy);
  broken.github.rest.checks.update = async () => { throw new Error("forbidden"); };
  const output = core();
  await gate.backfill({ github: broken.github, context, core: output, pullRequest: 1 });
  assert.equal(broken.created.at(-1).state, "failure");
  assert.ok(output.messages.some((message) => /Could not repair legacy source-attribution/.test(message)));
});

test("scoped refresh reports incomplete failure fencing and never reports success", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values);
  const create = github.rest.repos.createCommitStatus;
  github.rest.repos.createCommitStatus = async (status) => {
    if (status.state === "failure") throw new Error("fence response unknown");
    const result = await create(status);
    if (status.state === "success") values[0].body = "";
    return result;
  };
  const output = core();
  await assert.rejects(gate.backfill({ github, context, core: output, pullRequest: 1 }),
    /failure fencing is incomplete/);
  assert.deepEqual(output.messages, []);
  assert.ok(!output.messages.includes("Current dev pull request metadata checks refreshed."));
});

test("scoped refresh fails closed when a concurrent writer replaces its result", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values);
  const create = github.rest.repos.createCommitStatus;
  let raced = false;
  github.rest.repos.createCommitStatus = async (status) => {
    const result = await create(status);
    if (!raced && status.state === "success") {
      raced = true;
      await create({ ...status, state: "failure", description: "Concurrent result." });
    }
    return result;
  };
  const pauses = [];
  await assert.rejects(gate.backfill({
    github, context, core: core(), pullRequest: 1, pause: async (ms) => { pauses.push(ms); },
  }), /status changed during reconciliation/);
  assert.deepEqual(pauses, []);
  assert.equal(created.at(-1).state, "failure");
  assert.equal(created.at(-1).description, SUPERSEDED);
});

test("scoped refresh retries bounded stale read-backs until the written status is visible", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values);
  const list = github.rest.repos.listCommitStatusesForRef;
  let reads = 0;
  github.rest.repos.listCommitStatusesForRef = async (options) => {
    reads++;
    const full = await list(options);
    if (reads === 1) return { data: [] };
    if (reads === 2) return { data: full.data.slice(1) };
    return full;
  };
  const pauses = [];
  await gate.backfill({
    github, context, core: core(), pullRequest: 1, pause: async (ms) => { pauses.push(ms); },
  });
  assert.equal(reads, 3);
  assert.deepEqual(pauses, [500, 1000]);
  assert.deepEqual(created.map((status) => status.state), ["pending", "success"]);
});

test("scoped refresh waits past a stale older identical success and fails closed if still invisible", async () => {
  const values = [{ ...pr(marker), number: 1 }];
  const { github, created } = headFixture(values);
  await gate.backfill({ github, context, core: core(), pullRequest: 1, pause: async () => {} });
  const prior = (await github.rest.repos.listCommitStatusesForRef({ ref: "head" })).data;
  const list = github.rest.repos.listCommitStatusesForRef;
  let reads = 0;
  github.rest.repos.listCommitStatusesForRef = async (options) => {
    reads++;
    return reads === 1 ? { data: prior } : list(options);
  };
  const pauses = [];
  await gate.backfill({
    github, context, core: core(), pullRequest: 1, pause: async (ms) => { pauses.push(ms); },
  });
  assert.equal(reads, 2);
  assert.deepEqual(pauses, [500]);
  assert.equal(created.at(-1).state, "success");

  const stuck = headFixture([{ ...pr(marker), number: 1 }]);
  const stuckList = stuck.github.rest.repos.listCommitStatusesForRef;
  stuck.github.rest.repos.listCommitStatusesForRef = async (options) => {
    const full = await stuckList(options);
    return { data: full.data.slice(1) };
  };
  const stuckPauses = [];
  await assert.rejects(gate.backfill({
    github: stuck.github, context, core: core(), pullRequest: 1, pause: async (ms) => { stuckPauses.push(ms); },
  }), /not visible after reconciliation/);
  assert.deepEqual(stuckPauses, [500, 1000, 2000, 4000]);
  assert.equal(stuck.created.at(-1).state, "failure");
  assert.equal(stuck.created.at(-1).description, SUPERSEDED);
});

test("scoped refresh handles read-backs without numeric status ids safely", async () => {
  const { github, created } = headFixture([{ ...pr(marker), number: 1 }]);
  const create = github.rest.repos.createCommitStatus;
  const list = github.rest.repos.listCommitStatusesForRef;
  github.rest.repos.createCommitStatus = async (status) => {
    await create(status);
    return { data: {} };
  };
  let reads = 0;
  github.rest.repos.listCommitStatusesForRef = async (options) => {
    reads++;
    const full = await list(options);
    return { data: (reads === 1 ? full.data.slice(1) : full.data).map(({ id, ...rest }) => rest) };
  };
  const pauses = [];
  await gate.backfill({
    github, context, core: core(), pullRequest: 1, pause: async (ms) => { pauses.push(ms); },
  });
  assert.equal(reads, 2);
  assert.deepEqual(pauses, [500]);
  assert.deepEqual(created.map((status) => status.state), ["pending", "success"]);
});

test("statuses from another creator are never treated as an existing result", async () => {
  const { github, created } = headFixture([{ ...pr(marker), number: 1 }]);
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  const list = github.rest.repos.listCommitStatusesForRef;
  github.rest.repos.listCommitStatusesForRef = async (options) => {
    const { data } = await list(options);
    return { data: data.map((status) => ({ ...status, creator: { login: "someone-else" } })) };
  };
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  assert.deepEqual(created.map((status) => status.state), ["pending", "success", "pending", "success"]);
});

test("trusted dispatch rejects mixed inputs before requiring a legacy global-only helper", async () => {
  const fs = require("node:fs");
  const path = require("node:path");
  const workflow = fs.readFileSync(path.join(__dirname, "../workflows/workflow-lockdown-guard.yml"), "utf8");
  const script = workflow.match(
    /- name: Refresh current dev source metadata checks[\s\S]*?script: \|\n((?: {12}[^\n]*\n?)+)/,
  )[1].replace(/^ {12}/gm, "");
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const run = new AsyncFunction("require", "github", "context", "core", "process", script);
  let loaded = 0;
  let globalWrites = 0;
  const legacyRequire = () => {
    loaded++;
    // The old helper ignores the extra selector argument and refreshes all heads.
    return { backfill: async () => { globalWrites++; } };
  };
  for (const inputs of [{ promotion_sha: "a".repeat(40) }, { promotion_run: "1-1" }]) {
    await assert.rejects(run(legacyRequire, {}, { payload: { inputs } }, core(), {
      env: { SOURCE_PULL_REQUEST: "1" },
    }), /cannot be combined with promotion inputs/);
  }
  assert.equal(loaded, 0);
  assert.equal(globalWrites, 0);
});

test("head-bound scoped refresh skips a pull request that moved off the bound head", async () => {
  const bound = "a".repeat(40);
  const moved = headFixture([{ ...pr(marker), number: 1 }]);
  await gate.backfill({ github: moved.github, context, core: core(), pullRequest: 1, boundHead: bound });
  assert.equal(moved.created.length, 0);

  const current = headFixture([{ ...pr(marker), number: 1, head: { sha: bound } }]);
  await gate.backfill({ github: current.github, context, core: core(), pullRequest: 1, boundHead: bound });
  assert.equal(current.created.at(-1).sha, bound);
  assert.equal(current.created.at(-1).state, "success");
});

test("scoped refresh rejects invalid selectors and promotion mixing before any API call", async () => {
  for (const boundHead of ["", "x", "A".repeat(40), 1]) {
    await assert.rejects(gate.backfill({ github: {}, context, core: core(), pullRequest: 1, boundHead }),
      /Invalid or conflicting/);
  }
  await assert.rejects(gate.backfill({ github: {}, context, core: core(), boundHead: "a".repeat(40) }),
    /Invalid or conflicting/);
  for (const pullRequest of ["", "0", "-1", "1.5", "01", "9007199254740992", "x"]) {
    await assert.rejects(gate.backfill({ github: {}, context, core: core(), pullRequest }), /Invalid or conflicting/);
  }
  for (const options of [
    { head: "a".repeat(40) },
    { context: { ...context, payload: { inputs: { promotion_sha: "a".repeat(40) } } } },
    { context: { ...context, payload: { inputs: { promotion_run: "1-1" } } } },
  ]) {
    await assert.rejects(gate.backfill({
      github: {}, context, core: core(), pullRequest: 1, ...options,
    }), /Invalid or conflicting/);
  }
});

test("native checks fail shared heads regardless of individual source decisions", async () => {
  for (const peer of [pr(marker), pr(""), pr("malformed source"), pr("", [{ name: "attribution-exempt" }])]) {
    const values = [{ ...pr(marker), number: 1 }, { ...peer, number: 2 }];
    const { github } = headFixture(values);
    for (const number of [1, 2]) {
      const output = core();
      await gate.enforce({
        github, core: output,
        context: { ...context, payload: { pull_request: { number, head: { sha: "head" } } } },
      });
      assert.ok(output.messages.join("\n").includes("Multiple open dev pull requests"));
      assert.ok(!output.messages.join("\n").includes("attribution-exempt"));
    }
    values[1].head = { sha: "unique-peer" };
    const output = core();
    await gate.enforce({ github, context, core: output });
    assert.deepEqual(output.messages, []);
  }
});

test("backfill cannot bless opposite decisions on a shared SHA in either order", async () => {
  for (const reverse of [false, true]) {
    const values = [{ ...pr(marker), number: 1 }, { ...pr(""), number: 2 }];
    if (reverse) values.reverse();
    const { github, created } = headFixture(values);
    const args = { github, context, core: core(), pause: async () => {} };
    await gate.backfill(args);
    assert.ok(created.length);
    assert.ok(decided(created).every((status) => status.state === "failure"));
    values.find((value) => value.number === 2).body = marker;
    await gate.backfill(args);
    assert.ok(decided(created).every((status) => status.state === "failure"));
    values.find((value) => value.number === 2).head = { sha: "unique-peer" };
    await gate.backfill(args);
    assert.equal(created.at(-1).state, "success");
    assert.equal(created.filter((status) => status.sha === "head").at(-1).state, "success");
  }
});

test("peer membership changes invalidate refresh publication and deduplicated results", async () => {
  for (const stage of ["pause", "create", "complete", "deduplicate"]) {
    const values = [{ ...pr(marker), number: 1 }];
    const { github, created } = headFixture(values);
    const args = { github, context, core: core(), pause: async () => {} };
    if (stage === "deduplicate") await gate.backfill(args);
    let joined = false;
    const join = () => {
      if (joined) return;
      joined = true;
      values.push({ ...pr(""), number: 2 });
    };
    const create = github.rest.repos.createCommitStatus;
    const paginate = github.paginate;
    let lists = 0;
    github.paginate = paged(async (...params) => {
      // Initial batch listing, observed policy, then deduplication reread.
      if (stage === "deduplicate" && ++lists === 3) join();
      return paginate(...params);
    });
    github.rest.repos.createCommitStatus = async (status) => {
      const result = await create(status);
      if (stage === "create" && status.state === "pending") join();
      if (stage === "complete" && status.state === "success") join();
      return result;
    };
    args.pause = async () => { if (stage === "pause") join(); };
    await gate.backfill(args);
    assert.ok(joined);
    assert.equal(created.at(-1).state, "failure");
    values[1].state = "closed";
    await gate.backfill(args);
    assert.equal(created.at(-1).state, "success");
  }
});

test("native enforcement refuses stale event heads and changing membership", async () => {
  for (const stale of ["head", "base", "state", "membership"]) {
    const values = [{ ...pr(marker), number: 1 }];
    const { github } = headFixture(values);
    if (stale === "head") values[0].head = { sha: "new-head" };
    if (stale === "base") values[0].base = { ref: "main" };
    if (stale === "state") values[0].state = "closed";
    if (stale === "membership") {
      const paginate = github.paginate;
      let lists = 0;
      github.paginate = paged(async (...params) => {
        if (++lists === 2) values.push({ ...pr(""), number: 2 });
        return paginate(...params);
      });
    }
    const output = core();
    await gate.enforce({ github, context, core: output });
    assert.ok(output.messages.join("\n").includes("metadata changed or could not be verified"));
  }
});

test("separate departure events recover remaining peers without an edit to their PR", async () => {
  for (const action of ["synchronize", "closed", "edited"]) {
    for (const validPeer of [false, true]) {
      const old = "a".repeat(40);
      const next = "b".repeat(40);
      const values = [
        { ...pr(validPeer ? marker : ""), number: 1, head: { sha: old } },
        { ...pr(marker), number: 2, head: { sha: old } },
      ];
      const { github, created } = headFixture(values);
      const event = { ...context, payload: {
        action, before: old,
        pull_request: { ...values[1], head: { sha: old } },
      } };
      const collision = core();
      await gate.enforce({ github, context: event, core: collision });
      assert.ok(collision.messages.join("\n").includes("Multiple open dev pull requests"));
      created.push({ context: "source-attribution", sha: old, state: "failure",
        description: "Native collision result." });
      if (action === "synchronize") {
        values[1].head = { sha: next };
        event.payload.pull_request = values[1];
      } else if (action === "closed") {
        values[1].state = "closed";
      } else {
        values[1].base = { ref: "main" };
        event.payload.pull_request = values[1];
        event.payload.changes = { base: { ref: { from: "dev" } } };
      }
      const unchangedPeer = JSON.stringify(values[0]);
      await gate.departed({ github, context: event, core: core(), pause: async () => {} });
      assert.equal(created.filter((status) => status.sha === old).at(-1).state,
                   validPeer ? "success" : "failure");
      assert.equal(JSON.stringify(values[0]), unchangedPeer);
      assert.ok(created.every((status) => status.sha === old), "only the departed head is refreshed");
      if (action === "synchronize") {
        const ownResult = core();
        await gate.enforce({ github, context: event, core: ownResult });
        assert.deepEqual(ownResult.messages, []);
      }
    }
  }
});

test("non-departure events have no check writes and missing or invalid heads fail explicitly", async () => {
  for (const action of ["opened", "reopened", "labeled", "unlabeled", "edited", "closed", "synchronize"]) {
    const payload = { action, pull_request: { ...pr(marker), number: 2, base: { ref: "main" } } };
    await gate.departed({ github: {}, context: { ...context, payload }, core: core() });
  }
  const payload = { action: "synchronize", pull_request: { ...pr(marker), number: 2 } };
  await assert.rejects(gate.departed({ github: {}, context: { ...context, payload }, core: core() }),
                       /Missing departed head metadata/);
  payload.before = "unsafe/private-head";
  await assert.rejects(gate.departed({ github: {}, context: { ...context, payload }, core: core() }),
                       /Invalid departed head metadata/);
});

test("a remaining peer moving during departure refresh cannot redirect writes to its new head", async () => {
  const old = "a".repeat(40);
  const next = "b".repeat(40);
  const values = [{ ...pr(marker), number: 1, head: { sha: old } }];
  const { github, created } = headFixture(values);
  const event = { ...context, payload: {
    action: "closed", pull_request: { ...pr(marker), number: 2, head: { sha: old } },
  } };
  await gate.departed({
    github, context: event, core: core(),
    pause: async () => { values[0].head = { sha: next }; },
  });
  assert.ok(created.length);
  assert.ok(created.every((status) => status.sha === old));
  assert.equal(created.at(-1).state, "failure");
});

test("a peer leaving during publication supersedes the old collision snapshot", async () => {
  const values = [{ ...pr(marker), number: 1 }, { ...pr(""), number: 2 }];
  const { github, created } = headFixture(values);
  const create = github.rest.repos.createCommitStatus;
  let left = false;
  github.rest.repos.createCommitStatus = async (status) => {
    const result = await create(status);
    if (!left && status.state !== "pending") { left = true; values[1].state = "closed"; }
    return result;
  };
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  assert.match(created[1].description, /Multiple open dev/);
  assert.equal(created[2].description, SUPERSEDED);
  assert.equal(created.at(-1).state, "success");
});

test("normal refreshes list all open PRs once and query only associated heads thereafter", async () => {
  const values = Array.from({ length: 150 }, (_, index) => ({
    ...pr(marker), number: index + 1, head: { sha: `head-${index}` },
  }));
  const { github, created } = headFixture(values);
  const paginate = github.paginate;
  let fullLists = 0;
  let associations = 0;
  let requests = 0;
  for (const endpoints of Object.values(github.rest)) {
    for (const [name, invoke] of Object.entries(endpoints)) {
      endpoints[name] = async (...params) => { requests++; return invoke(...params); };
    }
  }
  github.paginate = paged(async (method, options) => {
    if (method === github.rest.pulls.list) { fullLists++; assert.equal(options.commit_sha, undefined); }
    else { associations++; assert.ok(options.commit_sha); }
    const result = await paginate(method, options);
    requests += Math.max(1, Math.ceil(result.length / options.per_page));
    return result;
  });
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  assert.equal(fullLists, 1);
  assert.equal(decided(created).length, values.length);
  assert.equal(associations, values.length * 3);
  assert.equal(requests, 902, "all read/write/page requests fit the standard 1000-request Actions quota");
  assert.ok(decided(created).every((status) => status.state === "success"));
});

test("larger refreshes stop explicitly before exhausting the Actions request quota", async () => {
  const values = Array.from({ length: 200 }, (_, index) => ({
    ...pr(marker), number: index + 1, head: { sha: `head-${index}` },
  }));
  const { github, created } = headFixture(values);
  const requests = countRequests(github);
  const output = core();
  await assert.rejects(gate.backfill({ github, context, core: output, pause: async () => {} }),
                       /request budget; retry after the rate-limit reset/);
  assert.ok(requests() <= 950);
  assert.ok(decided(created).length < values.length + 1);
  assert.equal(created.at(-1).state, "failure");
  assert.ok(!output.messages.includes("Current dev pull request metadata checks refreshed."));
});

test("budget exhaustion reserves failure fencing before and after completion", async () => {
  for (const requestLimit of [7, 8, 9]) {
    const { github, created } = headFixture([{ ...pr(marker), number: 1 }]);
    const requests = countRequests(github);
    await assert.rejects(gate.backfill({
      github, context, core: core(), requestLimit, pause: async () => {},
    }), /request budget/);
    assert.ok(requests() <= requestLimit);
    assert.equal(created.at(-1).state, "failure");
    assert.equal(created.at(-1).description, SUPERSEDED);
    if (requestLimit === 9) assert.equal(decided(created)[0].state, "success",
                                       "a completed success is superseded by a newer failure status");
  }
});

test("budget exhaustion fences an existing success when deduplication cannot be verified", async () => {
  const { github, created } = headFixture([{ ...pr(marker), number: 1 }]);
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  assert.equal(created.at(-1).state, "success");
  const requests = countRequests(github);
  await assert.rejects(gate.backfill({
    github, context, core: core(), requestLimit: 6, pause: async () => {},
  }), /request budget/);
  assert.ok(requests() <= 6);
  assert.equal(created.at(-1).state, "failure");
  assert.equal(created.at(-1).description, SUPERSEDED);
});

test("each pagination page is admitted before its request, including oversized listings", async () => {
  const { RefreshBudget } = require("./source-refresh-budget.cjs");
  const budget = new RefreshBudget(4);
  let requested = 0;
  let closed = false;
  const github = { paginate: { iterator: () => ({
    [Symbol.asyncIterator]() { return this; },
    async next() {
      requested++;
      return { done: false, value: { data: [], headers: { link: '<https://api.github.com/next>; rel="next"' } } };
    },
    async return() { closed = true; return { done: true }; },
  }) } };
  await assert.rejects(budget.list(github, () => {}, { per_page: 100 }), /request budget/);
  assert.equal(requested, 4);
  assert.equal(budget.used, 4);
  assert.ok(closed);
});

test("association omissions use a fresh full listing without hiding same-head peers", async () => {
  for (const peer of [false, true]) {
    const values = [{ ...pr(marker), number: 1 }];
    if (peer) values.push({ ...pr(""), number: 2 });
    const { github } = headFixture(values);
    const paginate = github.paginate;
    github.paginate = paged(async (method, options) => method === github.rest.pulls.list ?
      paginate(method, options) : [{ ...pr(marker), number: 3, state: "closed" }]);
    const output = core();
    await gate.enforce({ github, context, core: output });
    if (peer) assert.ok(output.messages.join("\n").includes("Multiple open dev pull requests"));
    else assert.deepEqual(output.messages, []);
    github.paginate = paged(async () => []);
    await assert.rejects(gate.enforce({ github, context, core: core() }), /membership could not be verified/);
  }
});

function failAssociations(github, status = 500) {
  const paginate = github.paginate;
  const failure = Object.assign(new Error("association unavailable"), { status });
  github.paginate = paged(async (method, options) => {
    if (method === github.rest.repos.listPullRequestsAssociatedWithCommit) throw failure;
    return paginate(method, options);
  });
  return failure;
}

test("association service failures use the complete census and report the fallback", async (t) => {
  const warnings = [];
  t.mock.method(console, "warn", (message) => warnings.push(message));
  for (const status of [500, 502, 503, 504]) {
    for (const peer of [false, true]) {
      const values = Array.from({ length: 150 }, (_, index) => ({
        ...pr(marker), number: index + 1, head: { sha: index ? `other-${index}` : "head" },
      }));
      if (peer) values.push({ ...pr(marker), number: 151 });
      const { github } = headFixture(values);
      failAssociations(github, status);
      const output = core();
      await gate.enforce({ github, context, core: output });
      if (peer) assert.match(output.messages.join("\n"), /Multiple open dev pull requests/);
      else assert.deepEqual(output.messages, []);
    }
  }
  assert.equal(warnings.length, 16);
  assert.ok(warnings.every((message) => message.includes("complete open-dev pull request census")));
});

test("association authorization, rate-limit and unclassified errors never use a fallback", async () => {
  for (const status of [401, 403, 404, 429, 501, "500", null]) {
    const { github } = headFixture([{ ...pr(marker), number: 1 }]);
    const paginate = github.paginate;
    let fullLists = 0;
    github.paginate = paged(async (method, options) => {
      if (method === github.rest.pulls.list) fullLists++;
      return paginate(method, options);
    });
    const failure = failAssociations(github, status);
    await assert.rejects(gate.enforce({ github, context, core: core() }), (error) => error === failure);
    assert.equal(fullLists, 0);
  }
});

test("a failed or incomplete fallback census cannot authorize membership", async (t) => {
  t.mock.method(console, "warn", () => {});
  for (const unavailable of [false, true]) {
    const { github } = headFixture([{ ...pr(marker), number: 1 }]);
    const failure = new Error("census unavailable");
    github.paginate = paged(async (method) => {
      if (method === github.rest.repos.listPullRequestsAssociatedWithCommit) {
        throw Object.assign(new Error("association unavailable"), { status: 500 });
      }
      if (unavailable) throw failure;
      return [];
    });
    await assert.rejects(gate.enforce({ github, context, core: core() }),
      unavailable ? (error) => error === failure : /membership could not be verified/);
  }
});

test("fallback census retains the stable metadata recheck", async (t) => {
  t.mock.method(console, "warn", () => {});
  const values = [{ ...pr(marker), number: 1 }];
  const { github } = headFixture(values);
  const paginate = github.paginate;
  let censuses = 0;
  github.paginate = paged(async (method, options) => {
    if (method === github.rest.pulls.list && ++censuses === 2) values[0].body = "";
    return paginate(method, options);
  });
  failAssociations(github);
  const output = core();
  await gate.enforce({ github, context, core: output });
  assert.match(output.messages.join("\n"), /metadata changed or could not be verified/);
});

test("fallback census requests remain inside the refresh budget and failure fencing", async (t) => {
  t.mock.method(console, "warn", () => {});
  const { github, created } = headFixture([{ ...pr(marker), number: 1 }]);
  const requests = countRequests(github);
  failAssociations(github);
  await assert.rejects(gate.backfill({
    github, context, core: core(), requestLimit: 8, pause: async () => {},
  }), /request budget/);
  assert.ok(requests() <= 8);
  assert.ok(created.length > 0);
  assert.ok(decided(created).every((status) => status.state === "failure"));
  assert.equal(created.at(-1).state, "failure");
});

test("associated ancestor commits, non-dev and closed PRs do not create head collisions", async () => {
  const values = [
    { ...pr(marker), number: 1 },
    { ...pr(""), number: 2, head: { sha: "descendant" } },
    { ...pr(""), number: 3, base: { ref: "main" } },
    { ...pr(""), number: 4, state: "closed" },
  ];
  const { github } = headFixture(values);
  github.paginate = paged(async () => values);
  const output = core();
  await gate.enforce({ github, context, core: output });
  assert.deepEqual(output.messages, []);
});

test("existing PR heads receive distinct current metadata results", async () => {
  const created = [];
  const github = {
    paginate: paged(async () => [1, 2].map((number) => ({
      ...pr(number === 1 ? marker : ""), number, head: { sha: `head-${number}` },
    }))),
    rest: {
      repos: { listPullRequestsAssociatedWithCommit() {} },
      pulls: {
        list() {},
        get: async ({ pull_number }) => ({
          data: { ...pr(pull_number === 1 ? marker : ""), head: { sha: `head-${pull_number}` } },
        }),
      },
    },
  };
  Object.assign(github.rest.repos, statusApi(created));
  await gate.backfill({ github, context, core: core(), pause: async () => {} });
  const results = decided(created);
  assert.deepEqual(results.map((status) => status.context), ["source-attribution", "source-attribution"]);
  assert.deepEqual(results.map((status) => status.state), ["success", "failure"]);
  assert.deepEqual(results.map((status) => status.sha), ["head-1", "head-2"]);
  assert.ok(!JSON.stringify(created).includes("attribution-exempt"));
});

test("unchanged decisions avoid repeated writes while body changes are reevaluated", async () => {
  let current = pr(marker);
  const created = [];
  const github = {
    paginate: paged(async () => [{ ...current, number: 1 }]),
    rest: {
      repos: { listPullRequestsAssociatedWithCommit() {} },
      pulls: { list() {}, get: async () => ({ data: current }) },
    },
  };
  Object.assign(github.rest.repos, statusApi(created));
  const args = { github, context, core: core(), pause: async () => {} };
  await gate.backfill(args);
  await gate.backfill(args);
  assert.equal(created.length, 2);
  current = pr("");
  await gate.backfill(args);
  assert.equal(created.length, 4);
  assert.equal(created[3].state, "failure");
});

test("changes during pacing and publication cannot leave a stale success", async () => {
  for (const scenario of [
    ...["pause", "create", "complete"].map((stage) => ({ stage, policy: false })),
    ...["pause", "create", "complete"].map((stage) => ({ stage, policy: true })),
  ]) {
    const changeAt = scenario.stage;
    let current = scenario.policy ? pr("", [{ name: "attribution-exempt" }]) : pr(marker);
    const created = [];
    let changed = false;
    const invalidate = () => { changed = true; current = pr(""); };
    const github = {
      paginate: paged(async () => [{ ...current, number: 1 }]),
      rest: {
        repos: { listPullRequestsAssociatedWithCommit() {} },
        pulls: { list() {}, get: async () => ({ data: current }) },
      },
    };
    const statuses = statusApi(created);
    Object.assign(github.rest.repos, statuses, {
      createCommitStatus: async (status) => {
        const result = await statuses.createCommitStatus(status);
        if (!changed && changeAt === "create" && status.state === "pending") invalidate();
        if (!changed && changeAt === "complete" && status.state === "success") invalidate();
        return result;
      },
    });
    await gate.backfill({
      github, context, core: core(),
      pause: async () => { if (!changed && changeAt === "pause") invalidate(); },
    });
    assert.ok(created.length);
    assert.equal(created.at(-1).state, "failure");
    if (changeAt === "complete") {
      assert.deepEqual(decided(created).slice(0, 2).map((status) => status.state), ["success", "failure"]);
    } else assert.ok(decided(created).every((status) => status.state === "failure"));
    assert.ok(!JSON.stringify(created).includes("attribution-exempt"));
  }
});

test("unverifiable publication is failed closed without exposing metadata", async () => {
  let published = false;
  const created = [];
  const github = {
    paginate: paged(async () => {
      if (published) throw new Error("metadata unavailable");
      return [{ ...pr(marker), number: 1 }];
    }),
    rest: {
      repos: { listPullRequestsAssociatedWithCommit() {} },
      pulls: { list() {}, get: async () => {
        if (published) throw new Error("metadata unavailable");
        return { data: pr(marker) };
      } },
    },
  };
  const statuses = statusApi(created);
  Object.assign(github.rest.repos, statuses, {
    createCommitStatus: async (status) => { published = true; return statuses.createCommitStatus(status); },
  });
  await assert.rejects(gate.backfill({ github, context, core: core(), pause: async () => {} }),
                       /Source metadata refresh failed for 1 PR/);
  assert.equal(created[0].state, "pending");
  assert.ok(decided(created).every((status) => status.state === "failure"));
  assert.equal(created.at(-1).state, "failure");
  assert.ok(!JSON.stringify(created).includes("attribution-exempt"));
});

test("unverifiable or unstable PRs do not starve later current heads", async () => {
  for (const unavailable of [false, true]) {
    const created = [];
    let reads = 0;
    const output = core();
    const github = {
      paginate: paged(async (_method, options) => {
        const number = options.commit_sha === "head-1" ? 1 : 2;
        if (options.commit_sha && number === 1 && unavailable) throw new Error("private diagnostic");
        return [1, 2].map((value) => ({
          ...pr(marker), number: value, head: { sha: `head-${value}` },
          ...(options.commit_sha && value === 1 ? { body: marker + "\n" + (++reads) } : {}),
        }));
      }),
      rest: {
        repos: { listPullRequestsAssociatedWithCommit() {} },
        pulls: { list() {}, get: async ({ pull_number }) => {
          if (pull_number === 1 && unavailable) throw new Error("private diagnostic");
          return { data: {
            ...pr(marker), head: { sha: `head-${pull_number}` },
            ...(pull_number === 1 ? { body: marker + "\n" + (++reads) } : {}),
          } };
        } },
      },
    };
    Object.assign(github.rest.repos, statusApi(created));
    await assert.rejects(gate.backfill({ github, context, core: output, pause: async () => {} }),
                         /Source metadata refresh failed for 1 PR/);
    assert.equal(created.at(-1).sha, "head-2");
    assert.equal(created.at(-1).state, "success");
    assert.ok(output.messages.some((message) => message.includes("continuing other PRs")));
    assert.ok(!output.messages.some((message) => message.includes("private diagnostic")));
  }
});

test("the existing compiler-owned native workflow origin needs no artifact rewrite", () => {
  const native = "<!-- gh-aw-workflow-id: ci-failure-fix-attempt -->";
  assert.equal(gate.validate("Authored body\n\n" + native), null);
  assert.ok(gate.validate("```html\n" + native + "\n```"));
  assert.ok(gate.validate(native + "\n" + native));
  assert.ok(gate.validate(native.replace("ci-failure-fix-attempt", "bad/private")));
  assert.ok(gate.validate("<!-- agent-worktrees:source machine=raw -->\n" + native));
  assert.ok(gate.validate(marker + "\n" + native));
  assert.ok(gate.validate(marker + "\n" + native.replace("ci-failure-fix-attempt", "bad/private")));
});
