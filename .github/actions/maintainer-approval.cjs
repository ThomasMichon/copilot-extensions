// Author-aware review gate for pull requests targeting dev.
//
// CODEOWNERS review cannot key off PR authorship, and ruleset bypass binds to
// the merging actor. This check instead encodes the policy directly:
//   * a PR authored by a non-Maintainer needs an APPROVED review from a
//     Maintainer (other than the author) on the PR's exact current head;
//   * a PR authored by a Maintainer needs a completed Copilot review
//     (APPROVED or COMMENTED) on the current head, or a Maintainer approval;
//   * a Maintainer's latest CHANGES_REQUESTED review blocks either case.
// The Maintainer roster is the root `*` entry of .github/CODEOWNERS on the
// base branch, never the PR head. Nothing from the PR head is executed.
const crypto = require("node:crypto");

const CONTEXT = "maintainer-approval";
const BASE = "dev";
const COPILOT_LOGINS = new Set(["copilot", "copilot-pull-request-reviewer[bot]"]);
const DECISIVE = new Set(["APPROVED", "CHANGES_REQUESTED", "DISMISSED"]);
const SHA = /^[0-9a-f]{40}$/;

function parseRoster(text) {
  const root = String(text).split("\n").map((line) => line.trim())
    .find((line) => line.split(/\s+/)[0] === "*");
  if (!root) throw new Error("CODEOWNERS has no root Maintainer roster.");
  const roster = root.split(/\s+/).slice(1)
    .filter((owner) => /^@[A-Za-z0-9-]+$/.test(owner))
    .map((owner) => owner.slice(1).toLowerCase());
  if (!roster.length) throw new Error("CODEOWNERS root Maintainer roster is empty.");
  return new Set(roster);
}

function isCopilot(user) {
  return user?.type === "Bot" && COPILOT_LOGINS.has(String(user.login || "").toLowerCase());
}

// Reviews are returned oldest first. COMMENTED reviews never replace a prior
// decisive state, matching GitHub's own latest-review semantics.
function decide(pr, reviews, roster) {
  const author = String(pr.user?.login || "").toLowerCase();
  const head = pr.head.sha;
  const latest = new Map();
  for (const review of reviews) {
    const login = String(review.user?.login || "").toLowerCase();
    if (!login || !DECISIVE.has(review.state)) continue;
    latest.set(login, review);
  }
  const maintainerReviews = [...latest].filter(([login]) => roster.has(login) && login !== author);
  const blockers = maintainerReviews.filter(([, review]) => review.state === "CHANGES_REQUESTED")
    .map(([login]) => login).sort();
  if (blockers.length) {
    return { ok: false, summary: `Changes requested by Maintainer(s): ${blockers.join(", ")}. ` +
      "Address the feedback and obtain a new review on the current head." };
  }
  const maintainerApproved = maintainerReviews.some(([, review]) =>
    review.state === "APPROVED" && review.commit_id === head);
  if (!roster.has(author)) {
    return maintainerApproved ?
      { ok: true, summary: "A Maintainer approved the current head." } :
      { ok: false, summary: `PR author ${pr.user?.login} is not a Maintainer: a Maintainer must ` +
        `approve the current head (${head.slice(0, 12)}). Approvals of earlier commits do not count.` };
  }
  if (maintainerApproved) return { ok: true, summary: "A Maintainer approved the current head." };
  const copilotReviewed = reviews.some((review) => isCopilot(review.user) &&
    review.commit_id === head && (review.state === "APPROVED" || review.state === "COMMENTED"));
  return copilotReviewed ?
    { ok: true, summary: "Maintainer-authored PR with a completed Copilot review on the current head. " +
      "Resolving Copilot's Medium/High findings remains the author's responsibility." } :
    { ok: false, summary: `Maintainer-authored PR is waiting for a Copilot review (or a Maintainer ` +
      `approval) on the current head (${head.slice(0, 12)}).` };
}

async function readRoster(github, context, ref) {
  const { data } = await github.rest.repos.getContent({ ...context.repo, path: ".github/CODEOWNERS", ref });
  return parseRoster(Buffer.from(data.content, data.encoding || "base64").toString("utf8"));
}

function ownedCheck(check) {
  return check.name === CONTEXT && check.app?.slug === "github-actions" &&
    /^maintainer-approval:[a-f0-9]{64}$/.test(check.external_id || "");
}

// Check runs belong to a commit, not a pull request, so every open dev PR
// whose head is this commit must pass for the shared check to succeed.
async function evaluateHead(github, context, headSha) {
  const open = await github.paginate(github.rest.pulls.list, {
    ...context.repo, state: "open", base: BASE, per_page: 100,
  });
  const roster = await readRoster(github, context, BASE);
  const decisions = [];
  for (const { number } of open.filter((pr) => pr.head.sha === headSha).sort((a, b) => a.number - b.number)) {
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
    if (pr.state !== "open" || pr.base.ref !== BASE || pr.head.sha !== headSha) continue;
    const reviews = await github.paginate(github.rest.pulls.listReviews, {
      ...context.repo, pull_number: number, per_page: 100,
    });
    decisions.push({ number, author: pr.user?.login, result: decide(pr, reviews, roster),
      reviews: reviews.map((review) => [review.id, review.state, review.commit_id]) });
  }
  if (!decisions.length) return null;
  const ok = decisions.every((d) => d.result.ok);
  const summary = decisions.length === 1 ? decisions[0].result.summary :
    decisions.map((d) => `#${d.number}: ${d.result.summary}`).join("\n") +
    (ok ? "" : "\nEvery open pull request sharing this commit must satisfy the policy.");
  const snapshot = JSON.stringify({ head: headSha, roster: [...roster].sort(),
    decisions: decisions.map(({ number, author, reviews }) => ({ number, author, reviews })) });
  return { ok, summary, numbers: decisions.map((d) => d.number), snapshot };
}

function digest(value) {
  return "maintainer-approval:" + crypto.createHash("sha256").update(JSON.stringify(value)).digest("hex");
}

// Completes this run's pending check and settles every earlier owned run on
// the head to the same conclusion, so a stale success never coexists with a
// newer failure.
async function settle({ github, context, existing, startedId, conclusion, output, external }) {
  const checks = [{ id: startedId }, ...existing.filter((check) => check.id !== startedId)];
  for (const check of checks) {
    if (check.status === "completed" && check.conclusion === conclusion && check.external_id === external) continue;
    await github.rest.checks.update({
      ...context.repo, check_run_id: check.id, external_id: external,
      status: "completed", conclusion, output,
    });
  }
}

// Evaluates until two consecutive reads agree, so a review that lands
// mid-evaluation is never settled from the older snapshot.
async function stableEvaluation(github, context, headSha, attempts) {
  let evaluated = await evaluateHead(github, context, headSha);
  for (let attempt = 1; evaluated; attempt++) {
    const again = await evaluateHead(github, context, headSha);
    if (again?.snapshot === evaluated.snapshot) break;
    evaluated = again;
    if (attempt >= attempts) throw new Error(`Reviews on ${headSha} kept changing; the next signal re-evaluates it.`);
  }
  return evaluated;
}

// Publishes the aggregate decision for one head; callers serialize per head.
// A pending check is created before anything is read, so the head fails
// closed if the evaluation errors or the job dies: an error settles it (and
// any earlier owned success) to failure before rethrowing, and a killed job
// leaves it pending.
async function publishHead({ github, context, core, headSha, attempts = 3 }) {
  if (!SHA.test(String(headSha || ""))) throw new Error("Invalid head commit.");
  const existing = (await github.paginate(github.rest.checks.listForRef, {
    ...context.repo, ref: headSha, check_name: CONTEXT, filter: "all", per_page: 100,
  })).filter(ownedCheck);
  const { data: started } = await github.rest.checks.create({
    ...context.repo, name: CONTEXT, head_sha: headSha, status: "in_progress",
    external_id: digest({ head: headSha, run: context.runId, pending: true }),
    output: { title: "Evaluating maintainer approval", summary: "Re-reading the pull request and its reviews." },
    details_url: `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`,
  });
  const finish = (conclusion, output, external) =>
    settle({ github, context, existing, startedId: started.id, conclusion, output, external });
  let evaluated;
  try {
    evaluated = await stableEvaluation(github, context, headSha, attempts);
  } catch (error) {
    const summary = `The maintainer-approval evaluation failed: ${error.message} ` +
      "Re-run the workflow or wait for the next pull request signal.";
    try {
      await finish("failure", { title: "Maintainer approval could not be evaluated", summary },
        digest({ head: headSha, error: error.message }));
      core.info(`${headSha}: failure - ${summary}`);
    } catch (settleError) {
      core.warning?.(`Could not settle ${headSha} as failed (its pending check still blocks): ${settleError.message}`);
    }
    throw error;
  }
  if (!evaluated) {
    const summary = `No open ${BASE} pull request currently has this head; reopening one re-evaluates it.`;
    await finish("failure", { title: "No open pull request on this head", summary },
      digest({ head: headSha, open: false }));
    core.info(`${headSha}: failure - ${summary}`);
    return null;
  }
  const conclusion = evaluated.ok ? "success" : "failure";
  const output = { title: evaluated.ok ? "Maintainer approval satisfied" : "Maintainer approval required",
    summary: evaluated.summary };
  await finish(conclusion, output,
    digest({ snapshot: evaluated.snapshot, ok: evaluated.ok, summary: evaluated.summary }));
  core.info(`${headSha} (PR ${evaluated.numbers.map((n) => "#" + n).join(", ")}): ${conclusion} - ${evaluated.summary}`);
  return { head: headSha, numbers: evaluated.numbers, conclusion };
}

// Resolves the heads to (re-)evaluate. A push to the base branch can only be
// a reviewed CODEOWNERS (roster) change, which affects every open base PR;
// every other event defers to the shared PR-signal selection.
async function resolveHeads({ github, context }) {
  let pulls;
  if (context.eventName === "push") {
    if (context.ref !== `refs/heads/${BASE}`) throw new Error(`Unexpected push ref: ${context.ref}`);
    pulls = (await github.paginate(github.rest.pulls.list, {
      ...context.repo, state: "open", base: BASE, per_page: 100,
    })).map((pr) => ({ head_sha: pr.head.sha }));
  } else {
    ({ pulls } = await require("./pr-signal.cjs").resolvePulls({ github, context, base: BASE }));
  }
  return [...new Set(pulls.map((pr) => pr.head_sha).filter((sha) => SHA.test(String(sha))))].sort();
}

module.exports = { CONTEXT, parseRoster, decide, publishHead, resolveHeads };
