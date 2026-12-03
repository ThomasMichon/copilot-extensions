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

async function evaluatePR(github, context, number) {
  const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
  if (pr.state !== "open" || pr.base.ref !== BASE) return null;
  const roster = await readRoster(github, context, BASE);
  const reviews = await github.paginate(github.rest.pulls.listReviews, {
    ...context.repo, pull_number: number, per_page: 100,
  });
  const result = decide(pr, reviews, roster);
  const external = "maintainer-approval:" + crypto.createHash("sha256").update(JSON.stringify({
    head: pr.head.sha, author: pr.user?.login, ok: result.ok, summary: result.summary,
    reviews: reviews.map((review) => [review.id, review.state, review.commit_id]),
  })).digest("hex");
  return { pr, result, external };
}

// Publishes the result as a check run on the current head and settles any
// earlier owned runs on that head to the same conclusion, so a stale success
// can never coexist with a newer failure.
async function publish({ github, context, core, number }) {
  const evaluated = await evaluatePR(github, context, number);
  if (!evaluated) {
    core.info(`PR #${number} is not an open ${BASE} pull request; nothing to publish.`);
    return null;
  }
  const { pr, result, external } = evaluated;
  const { data: current } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
  if (current.head.sha !== pr.head.sha) {
    core.info(`PR #${number} head moved during evaluation; the newer head's own event re-evaluates it.`);
    return null;
  }
  const conclusion = result.ok ? "success" : "failure";
  const output = { title: result.ok ? "Maintainer approval satisfied" : "Maintainer approval required",
    summary: result.summary };
  const existing = (await github.paginate(github.rest.checks.listForRef, {
    ...context.repo, ref: pr.head.sha, check_name: CONTEXT, filter: "all", per_page: 100,
  })).filter(ownedCheck);
  await github.rest.checks.create({
    ...context.repo, name: CONTEXT, head_sha: pr.head.sha, external_id: external,
    status: "completed", conclusion, output,
    details_url: `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`,
  });
  for (const check of existing) {
    if (check.conclusion === conclusion && check.external_id === external) continue;
    await github.rest.checks.update({
      ...context.repo, check_run_id: check.id, external_id: external,
      status: "completed", conclusion, output,
    });
  }
  core.info(`PR #${number} ${pr.head.sha}: ${conclusion} - ${result.summary}`);
  return { number, head: pr.head.sha, conclusion };
}

// Review events arrive through a workflow_run bridge whose payload is not
// trusted for decisions; it only selects which open dev PRs to re-evaluate.
async function reconcileHead({ github, context, core, headSha, numbers = [] }) {
  if (!/^[0-9a-f]{40}$/.test(String(headSha || ""))) throw new Error("Invalid head commit.");
  const open = await github.paginate(github.rest.pulls.list, {
    ...context.repo, state: "open", base: BASE, per_page: 100,
  });
  const selected = new Set(numbers.filter((n) => Number.isSafeInteger(n) && n > 0));
  for (const pr of open) if (pr.head.sha === headSha) selected.add(pr.number);
  const results = [];
  for (const number of [...selected].sort((a, b) => a - b)) {
    results.push(await publish({ github, context, core, number }));
  }
  if (!results.length) core.info(`No open ${BASE} pull request currently has head ${headSha}.`);
  return results;
}

module.exports = { CONTEXT, parseRoster, decide, publish, reconcileHead };
