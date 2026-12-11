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
const CONTEXT = "maintainer-approval";
const BASE = "dev";
const CI_PATH = ".github/workflows/ci.yml";
const REVIEW_DISPATCH_EVENT = "maintainer-approval-review-submitted";
const COPILOT_LOGINS = new Set(["copilot", "copilot-pull-request-reviewer[bot]"]);
const DECISIVE = new Set(["APPROVED", "CHANGES_REQUESTED", "DISMISSED"]);
const SHA = /^[0-9a-f]{40}$/;
const { repairLegacyCheckRuns } = require("./legacy-check-runs.cjs");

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

// Commit statuses belong to a commit, not a pull request, so every open dev PR
// whose head is this commit must pass for the shared check to succeed.
async function evaluateHead(github, context, headSha) {
  const open = await github.paginate(github.rest.pulls.list, {
    ...context.repo, state: "open", base: BASE, per_page: 100,
  });
  const roster = await readRoster(github, context, BASE);
  const decisions = [];
  const reviewsThrough = { at: 0, ids: [] };
  for (const { number } of open.filter((pr) => pr.head.sha === headSha).sort((a, b) => a.number - b.number)) {
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: number });
    if (pr.state !== "open" || pr.base.ref !== BASE || pr.head.sha !== headSha) continue;
    const reviews = await github.paginate(github.rest.pulls.listReviews, {
      ...context.repo, pull_number: number, per_page: 100,
    });
    for (const review of reviews) {
      const at = Date.parse(review.submitted_at || "");
      if (at > reviewsThrough.at) Object.assign(reviewsThrough, { at, ids: [String(review.id)] });
      else if (at === reviewsThrough.at) reviewsThrough.ids.push(String(review.id));
    }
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
  return { ok, summary, numbers: decisions.map((d) => d.number), snapshot, reviewsThrough };
}

// Commit statuses cap descriptions at 140 characters; the full summary is
// logged in the workflow run that target_url links to.
function describe(text) {
  const value = String(text).replace(/\s+/g, " ").trim();
  return value.length > 140 ? value.slice(0, 137) + "..." : value;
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

// Each status records in its target_url fragment what the scheduled catch-up
// needs to know: a completed decision records when the newest review it read
// was submitted and, because that time has one-second precision, which reviews
// from that second it read (`reviews-through=<time>&read=<id>,...` or `none`).
// A pending or fail-closed status records which consecutive incomplete attempt
// it is (`incomplete=<n>`).
const RETRY_LIMIT = 6;
const RETRY_BASE_MS = 10 * 60 * 1000;

function statusMarker(targetUrl) {
  const match = /#(reviews-through|incomplete)=([^#&]+)(?:&read=([0-9,]+))?$/.exec(String(targetUrl || ""));
  if (!match) return null;
  if (match[1] === "incomplete") {
    const attempt = Number(match[2]);
    return Number.isInteger(attempt) && attempt > 0 && !match[3] ? { incomplete: attempt } : null;
  }
  const at = match[2] === "none" ? 0 : Date.parse(match[2]);
  return Number.isFinite(at) ? { reviewsThrough: at, read: new Set((match[3] || "").split(",")) } : null;
}

// Counts consecutive incomplete attempts from the head's latest status. The
// read precedes the pending write so that write already carries the count; if
// it fails, counting restarts rather than delaying the fail-closed write. The
// combined status lists each context's latest status once, so this context is
// normally on the first page; later pages are read until it is found.
async function nextAttempt(github, context, core, headSha) {
  try {
    for (let page = 1; ; page++) {
      const { data } = await github.rest.repos.getCombinedStatusForRef({
        ...context.repo, ref: headSha, per_page: 100, page,
      });
      const statuses = data.statuses || [];
      const latest = statuses.find((status) => status.context === CONTEXT);
      if (latest) return (statusMarker(latest.target_url)?.incomplete || 0) + 1;
      if (statuses.length < 100) return 1;
    }
  } catch (error) {
    core.warning?.(`Could not read the previous ${CONTEXT} status on ${headSha}: ${error.message}`);
    return 1;
  }
}

// Publishes the aggregate decision for one head as a commit status; callers
// serialize per head. The latest status for the context is the one GitHub
// counts, so a newer result always replaces an older one. A pending status is
// written before any review is read, so the head fails closed if the evaluation
// errors or the job dies: an error publishes a failure before rethrowing, and
// a killed job leaves it pending. Both stay marked incomplete for catch-up.
async function publishHead({ github, context, core, headSha, attempts = 3 }) {
  if (!SHA.test(String(headSha || ""))) throw new Error("Invalid head commit.");
  const runUrl = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  const incomplete = `${runUrl}#incomplete=${await nextAttempt(github, context, core, headSha)}`;
  const completed = ({ at, ids }) => `${runUrl}#reviews-through=` +
    (at ? `${new Date(at).toISOString()}&read=${[...ids].sort().join(",")}` : "none");
  const publish = (state, description, targetUrl = incomplete) => github.rest.repos.createCommitStatus({
    ...context.repo, sha: headSha, context: CONTEXT, state, description: describe(description),
    target_url: targetUrl,
  });
  const repair = (ok, summary) =>
    repairLegacyCheckRuns({ github, context, core, sha: headSha, name: CONTEXT, ok, summary });
  // A final write whose response is lost may still have been accepted, so it
  // is superseded with an incomplete failure before the error propagates.
  const finish = async (state, summary, label = headSha, targetUrl = incomplete) => {
    try {
      await publish(state, summary, targetUrl);
    } catch (error) {
      try {
        await publish("failure", `The maintainer-approval result could not be confirmed: ${error.message}`);
      } catch (fenceError) {
        core.warning?.(`Could not publish ${headSha} as failed: ${fenceError.message}`);
      }
      throw error;
    }
    core.info(`${label}: ${state} - ${summary}`);
    if (state !== "success") await repair(false, summary);
  };
  await publish("pending", "Re-reading the pull request and its reviews.");
  let evaluated;
  try {
    evaluated = await stableEvaluation(github, context, headSha, attempts);
    if (evaluated?.ok) {
      // Keep the status pending through legacy repair, then read the live
      // roster, reviews and same-head PRs again before releasing the gate.
      await repair(true, evaluated.summary);
      evaluated = await stableEvaluation(github, context, headSha, attempts);
    }
  } catch (error) {
    const summary = `The maintainer-approval evaluation failed: ${error.message} ` +
      "Re-run the workflow or wait for the next pull request signal.";
    try {
      await finish("failure", summary);
    } catch (publishError) {
      core.warning?.(`Could not publish ${headSha} as failed (its pending status still blocks): ${publishError.message}`);
    }
    throw error;
  }
  if (!evaluated) {
    await finish("failure", `No open ${BASE} pull request currently has this head; reopening one re-evaluates it.`,
      headSha, completed({ at: 0 }));
    return null;
  }
  const state = evaluated.ok ? "success" : "failure";
  await finish(state, evaluated.summary,
    `${headSha} (PR ${evaluated.numbers.map((n) => "#" + n).join(", ")})`, completed(evaluated.reviewsThrough));
  return { head: headSha, numbers: evaluated.numbers, conclusion: state };
}

// Every run Copilot's review triggers -- the signal and any workflow_run it
// would wake -- is held for Actions approval, so Copilot's review never wakes
// this check. A schedule instead re-evaluates each open base head authored by a
// collaborator (Contributor or Maintainer) that has no status yet, a submitted
// review its latest completed status did not read, or an incomplete latest
// status (left pending by a killed job, or failed closed on an error) whose
// backoff has elapsed. A completed evaluation records the reviews it read, so a
// head is caught up once per review, including one that landed after its last
// read. Incomplete attempts retry after 10, 20, 40, 80 and 160 minutes and
// then wait for the next review or signal. A status without a marker predates
// them and is compared by its own time.
const COLLABORATOR_AUTHORS = new Set(["OWNER", "COLLABORATOR"]);
const STALE_QUERY = `query($owner: String!, $repo: String!, $base: String!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, baseRefName: $base, first: 50, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        headRefOid
        authorAssociation
        reviews(last: 10, states: [APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED]) {
          nodes { submittedAt databaseId: fullDatabaseId }
        }
        commits(last: 1) { nodes { commit { oid status { context(name: "${CONTEXT}") { createdAt targetUrl } } } } }
      }
    }
  }
}`;

function needsCatchUp(reviews, status, now) {
  const statusAt = Date.parse(status?.createdAt || "");
  if (!Number.isFinite(statusAt)) return true;
  const marker = statusMarker(status.targetUrl);
  if (marker?.reviewsThrough !== undefined) {
    return reviews.some(({ at, id }) => at > marker.reviewsThrough ||
      (at === marker.reviewsThrough && !marker.read.has(id)));
  }
  if (reviews.some(({ at }) => at > statusAt)) return true;
  return Boolean(marker) && marker.incomplete < RETRY_LIMIT &&
    now - statusAt >= RETRY_BASE_MS * 2 ** (marker.incomplete - 1);
}

async function staleHeads({ github, context, now = Date.now() }) {
  const heads = new Set();
  let cursor = null;
  do {
    const { repository } = await github.graphql(STALE_QUERY, { ...context.repo, base: BASE, cursor });
    const page = repository.pullRequests;
    for (const pr of page.nodes) {
      const commit = pr.commits.nodes[0]?.commit;
      if (!COLLABORATOR_AUTHORS.has(pr.authorAssociation)) continue;
      if (!SHA.test(String(pr.headRefOid || "")) || commit?.oid !== pr.headRefOid) continue;
      const reviews = pr.reviews.nodes.map((r) => ({ at: Date.parse(r.submittedAt || ""), id: String(r.databaseId) }))
        .filter(({ at }) => Number.isFinite(at));
      if (needsCatchUp(reviews, commit.status?.context, now)) heads.add(pr.headRefOid);
    }
    cursor = page.pageInfo.hasNextPage ? page.pageInfo.endCursor : null;
  } while (cursor);
  return [...heads].sort();
}

// Resolves the heads to (re-)evaluate. A push to the base branch can only be
// a reviewed CODEOWNERS (roster) change and a scoped rollout dispatch can
// affect every open base PR, and scheduled / completed-CI / webhook-dispatch
// runs catch up reviews whose own signal was held. Other events use the shared
// PR-signal selection. GitHub delays scheduled runs by up to hours under load,
// or drops them, so every signal run and every completed CI run also catches
// up stale heads (on signal runs, concurrently with the signal's own
// selection, best-effort so the signal's heads are still evaluated if it fails).
async function resolveHeads({ github, context, core }) {
  const inputs = context.payload.inputs;
  const allOpen = context.eventName === "workflow_dispatch" &&
    [true, "true"].includes(inputs?.all_open);
  if (allOpen && (context.ref !== "refs/heads/main" || String(inputs?.pull_request_number || "").trim())) {
    throw new Error("An all-open refresh requires main and cannot select a PR number.");
  }
  if (context.eventName === "schedule") return staleHeads({ github, context });
  if (context.eventName === "workflow_run" && context.payload?.workflow_run?.path === CI_PATH) {
    return staleHeads({ github, context });
  }
  if (context.eventName === "repository_dispatch") {
    const action = String(context.payload?.action || "");
    if (action !== REVIEW_DISPATCH_EVENT) {
      throw new Error(`Unexpected repository_dispatch action: ${action}`);
    }
    const rawNumber = String(context.payload?.client_payload?.pull_request_number ?? "").trim();
    if (!rawNumber) return staleHeads({ github, context });
    if (!/^[1-9][0-9]*$/.test(rawNumber)) {
      throw new Error(`Invalid pull request number: ${rawNumber}`);
    }
    const stale = staleHeads({ github, context }).catch((error) => {
      core?.warning?.(`Could not catch up heads with unread reviews: ${error.message}`);
      return [];
    });
    const { data: pr } = await github.rest.pulls.get({ ...context.repo, pull_number: Number(rawNumber) });
    const heads = new Set(
      pr.state === "open" && pr.base.ref === BASE && SHA.test(String(pr.head?.sha || "")) ? [pr.head.sha] : [],
    );
    for (const head of await stale) heads.add(head);
    return [...heads].sort();
  }
  const stale = context.eventName !== "workflow_run" ? [] : staleHeads({ github, context }).catch((error) => {
    core?.warning?.(`Could not catch up heads with unread reviews: ${error.message}`);
    return [];
  });
  let pulls;
  if (context.eventName === "push" || allOpen) {
    if (!allOpen && context.ref !== `refs/heads/${BASE}`) throw new Error(`Unexpected push ref: ${context.ref}`);
    pulls = (await github.paginate(github.rest.pulls.list, {
      ...context.repo, state: "open", base: BASE, per_page: 100,
    })).map((pr) => ({ head_sha: pr.head.sha }));
  } else {
    ({ pulls } = await require("./pr-signal.cjs").resolvePulls({ github, context, base: BASE }));
  }
  const heads = new Set(pulls.map((pr) => pr.head_sha).filter((sha) => SHA.test(String(sha))));
  for (const head of await stale) heads.add(head);
  return [...heads].sort();
}

module.exports = {
  CONTEXT, CI_PATH, REVIEW_DISPATCH_EVENT,
  parseRoster, decide, publishHead, resolveHeads, staleHeads,
};
