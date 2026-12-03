// Required contexts used to be API-created check runs and are now commit
// statuses. When a check run and a status share a required name, GitHub
// requires both to pass, so a legacy failed or unfinished run on a head keeps
// blocking. After a status is published, this completes those legacy runs with
// the same decision. Only runs this workflow created through the API are
// touched: github-actions runs whose details URL is a bare Actions run URL or
// the check run's own page (workflow job check runs link to `/job/<id>`).
//
// Best effort: errors are reported and never change the published status. A
// failed repair leaves the legacy run unsuccessful, which still blocks.
async function repairLegacyCheckRuns({ github, context, core, sha, name, ok, summary, invoke = (op) => op() }) {
  try {
    const { owner, repo } = context.repo;
    const repository = `${context.serverUrl}/${owner}/${repo}`;
    const runs = `${repository}/actions/runs/`;
    const owned = (run) => {
      const url = String(run.details_url || "");
      return url === `${repository}/runs/${run.id}` ||
        (url.startsWith(runs) && /^[0-9]+$/.test(url.slice(runs.length)));
    };
    // `filter: "all"` does not disable pagination, so read every page; each
    // request goes through `invoke` to stay within the caller's budget.
    const perPage = 100;
    const all = [];
    for (let page = 1; ; page += 1) {
      const { data } = await invoke(() => github.rest.checks.listForRef({
        ...context.repo, ref: sha, check_name: name, filter: "all", per_page: perPage, page,
      }));
      const batch = data.check_runs || [];
      all.push(...batch);
      if (batch.length < perPage || all.length >= Number(data.total_count ?? Infinity)) break;
    }
    const stale = all.filter((run) =>
      run.name === name && run.head_sha === sha && run.app?.slug === "github-actions" &&
      owned(run) &&
      // A failure decision only needs to finish unfinished runs; completed
      // failures already agree with it.
      (ok ? !(run.status === "completed" && run.conclusion === "success") : run.status !== "completed"));
    for (const run of stale) {
      await invoke(() => github.rest.checks.update({
        ...context.repo, check_run_id: run.id, status: "completed",
        conclusion: ok ? "success" : "failure", output: { title: name, summary: String(summary) },
      }));
    }
    return stale.length;
  } catch (error) {
    core?.warning?.(`Could not repair legacy ${name} check runs on ${sha}; they keep their current result: ${error.message}`);
    return null;
  }
}

module.exports = { repairLegacyCheckRuns };
