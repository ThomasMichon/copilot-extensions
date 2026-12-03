// Shared helpers for trusted consumers of the token-less "Pull request signal"
// workflow. Consumers run via `workflow_run` (definition from the default
// branch) or `workflow_dispatch`, never `pull_request_target`. The signal
// payload only selects which pull requests to re-evaluate: every value used
// for a decision is re-read from the API here.
const SIGNAL = "Pull request signal";
// `workflow_run.name` is the run name (the signal's `run-name`, which carries a
// commit hint), so the triggering workflow is identified by its file path.
const SIGNAL_PATH = ".github/workflows/pr-signal.yml";
const SHA = /^[0-9a-f]{40}$/;
const { repairLegacyCheckRuns } = require("./legacy-check-runs.cjs");

function selection(context) {
  if (context.eventName === "workflow_run") {
    const run = context.payload.workflow_run || {};
    if (run.path !== SIGNAL_PATH) throw new Error(`Unexpected triggering workflow: ${run.path}`);
    if (!SHA.test(String(run.head_sha || ""))) throw new Error("Invalid head commit.");
    const numbers = (run.pull_requests || []).map((pr) => pr.number)
      .filter((n) => Number.isSafeInteger(n) && n > 0);
    // The signal's run name carries the push's previous head (an unverified
    // hint), so peers left on a head another PR pushed away from re-evaluate.
    const hint = /^Pull request signal ([0-9a-f]{40})$/.exec(String(run.display_title || ""));
    const departedSha = hint && hint[1] !== run.head_sha ? hint[1] : null;
    return { headSha: run.head_sha, departedSha, numbers };
  }
  if (context.eventName === "workflow_dispatch") {
    const raw = String(context.payload.inputs?.pull_request_number || "").trim();
    if (!/^[1-9][0-9]*$/.test(raw)) throw new Error(`Invalid pull request number: ${raw}`);
    return { headSha: null, departedSha: null, numbers: [Number(raw)] };
  }
  throw new Error(`Unsupported event: ${context.eventName}`);
}

function summarize(pr) {
  return {
    number: pr.number,
    head_sha: pr.head.sha,
    base_sha: pr.base.sha,
    author: pr.user?.login || "",
    draft: Boolean(pr.draft),
  };
}

// Returns the open pull requests into `base` that the event selects: the
// signal's own PR numbers, every open `base` PR whose current head is the
// signalled commit (fork runs carry no PR numbers), and every open `base` PR
// still on the head a push just departed from. Dispatch selects one PR.
async function resolvePulls({ github, context, base }) {
  const { headSha, departedSha, numbers } = selection(context);
  const selected = new Set(numbers);
  const heads = new Set([headSha, departedSha].filter(Boolean));
  if (heads.size) {
    const open = await github.paginate(github.rest.pulls.list, {
      ...context.repo, state: "open", base, per_page: 100,
    });
    for (const pr of open) if (heads.has(pr.head.sha)) selected.add(pr.number);
  }
  const pulls = [];
  for (const number of [...selected].sort((a, b) => a - b)) {
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
    if (pr.state === "open" && pr.base.ref === base) pulls.push(summarize(pr));
  }
  return { headSha, pulls };
}

// Commit-scoped checks are shared by every PR on a head, so consumers that
// publish them serialize per head and reconcile that head's PRs in order.
function groupByHead(pulls) {
  const groups = new Map();
  for (const pr of pulls) {
    if (!groups.has(pr.head_sha)) groups.set(pr.head_sha, []);
    groups.get(pr.head_sha).push(pr.number);
  }
  return [...groups].map(([head, numbers]) => ({ head, numbers }));
}

function runUrl(context) {
  return `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
}

// Required results are commit statuses: an API-created check run is attached
// to an arbitrary Actions check suite on the commit and stops counting toward
// the required context once that suite's workflow reruns.
async function startStatus({ github, context, name, headSha }) {
  if (!SHA.test(String(headSha || ""))) throw new Error("Invalid head commit.");
  const { data } = await github.rest.repos.createCommitStatus({
    ...context.repo, sha: headSha, context: name, state: "pending",
    target_url: runUrl(context), description: "Evaluating the current head.",
  });
  return data.id;
}

// Publishes the final status for a head started by startStatus. The result only
// counts while the PR is still open on `base` at the evaluated head; otherwise
// it fails as superseded and the newer head's own signal re-evaluates it.
async function finishStatus({ github, context, core, name, number, headSha, base, outcome }) {
  const isCurrent = async () => {
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
    return pr.state === "open" && pr.base.ref === base && pr.head.sha === headSha;
  };
  const repair = (ok, summary) =>
    repairLegacyCheckRuns({ github, context, core, sha: headSha, name, ok, summary });
  const passed = `${name} passed on the current head.`;
  let current = await isCurrent();
  if (current && outcome === "success") {
    await repair(true, passed);
    current = await isCurrent();
  }
  const ok = current && outcome === "success";
  const summary = !current ?
    "The pull request changed during evaluation; this result is superseded." :
    ok ? passed :
    `${name} failed on the current head (job outcome: ${outcome}). See the workflow run.`;
  const publish = (state, description) => github.rest.repos.createCommitStatus({
    ...context.repo, sha: headSha, context: name, state,
    target_url: runUrl(context), description: description.slice(0, 140),
  });
  try {
    await publish(ok ? "success" : "failure", summary);
  } catch (error) {
    // The lost write may still have been accepted; supersede it with a failure.
    try {
      await publish("failure", `The ${name} result could not be confirmed: ${error.message}`);
    } catch (fenceError) {
      core.warning?.(`Could not publish ${headSha} as failed: ${fenceError.message}`);
    }
    throw error;
  }
  if (!ok) await repair(false, summary);
  core.info(`PR #${number} ${headSha}: ${name} ${ok ? "success" : "failure"} - ${summary}`);
  return ok;
}

module.exports = { SIGNAL, SIGNAL_PATH, selection, resolvePulls, groupByHead, startStatus, finishStatus };
