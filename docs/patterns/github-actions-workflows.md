# GitHub Actions Workflow Efficiency and Queue Hygiene

GitHub Actions on public repositories share a fixed account-wide concurrency ceiling (**20 concurrent jobs total**, **5 concurrent macOS jobs** on GitHub Free). Workflows that fan out dozens of uncancelled jobs, chain many tiny sequential jobs, or run uncached setup on every push starve every pull request and promotion in the repository.

This pattern governs every workflow under `.github/workflows/`. Mechanical rules are enforced in CI by `tools/check-workflow-hygiene.py`.

## Concurrency and cancellation

- **Every workflow triggered by `pull_request` or `push` on `pr/**` must declare `concurrency:`.** Put `concurrency:` at the workflow level unless independent jobs genuinely need separate serialization keys.
- **Cancel superseded PR runs.** Set `cancel-in-progress: true` (or `${{ github.event_name == 'pull_request' }}` when shared with `workflow_dispatch`) so a new push stops stale jobs immediately instead of stacking duplicate waves on the runner queue.
- **Keep retries isolated when needed.** If a required workflow distinguishes failed-job retries from fresh pushes (as `ci.yml` does), isolate retries by `github.run_attempt > 1` rather than disabling PR cancellation.
- **Reserve `cancel-in-progress: false` for serialized state/status publishers.** Use it only for promotion/release pipelines, commit-status publishers, or branch-mutation jobs that must settle in order—and serialize at the earliest job (workflow level) so superseded runs do not boot a `resolve` VM only to be cancelled downstream.

## Path scoping and job consolidation

- **Do not run all subsystems for any matching path.** A `pull_request` workflow that covers multiple plugins or libraries must use a fast changed-files job (`ubuntu-latest`, <30 s) to compute affected subsystems, and gate each job or step with `if:` so single-plugin PRs run only that plugin's checks. Fail closed (select all subsystems) on `workflow_dispatch`, shared-library changes, or unavailable diff history.
- **Consolidate per-OS jobs onto warm, cached runners.** Never spawn one VM per plugin or per shell-host matrix cell when the steps share the same OS, checkout, and Python/`uv` setup. Group related tests into a small number of balanced OS shards (typically 1–2 `ubuntu-latest`, 1–2 `macos-latest`, and 2–6 `windows-latest` jobs even on full shared-library changes).
- **Protect the 5-slot macOS ceiling.** Keep `pull_request` workflows to at most **4 `macos-*` jobs** (prefer 1–2). Combine small macOS checks onto an existing macOS job in the same workflow rather than allocating another runner.
- **Cache toolchains and managed interpreters.** Enable `enable-cache: true` on `astral-sh/setup-uv` and cache `UV_PYTHON_INSTALL_DIR` with `actions/cache@v4` keyed by OS and exact CPython version triplet when installing multiple managed interpreters.
- **Size job timeouts to real measured runtime.** Do not pack long Windows PowerShell admission suites into a tight `timeout-minutes: 8` cap that deterministically cancels runs after burning runner time; keep individual pytest step timeouts tight while giving consolidated jobs sufficient outer headroom.

## Queue hops and event cascades

- **Minimize serial `needs:` hops.** Every `needs:` edge returns to the back of the global FIFO runner queue. Under backlog, a 9-hop workflow pays 9× queue wait. Combine adjacent jobs that share the same runner OS, permissions, and environment boundary into sequential steps of one job. Never split a 10-second `resolve` step from a 10-second `evaluate` step across two VMs when one VM with workflow-level concurrency provides the same serialization.
- **Keep `workflow_run` cascades lean.** Coalesce burst PR signals with per-PR concurrency before waking downstream `workflow_run` consumers (preserving distinct `github.event.before` hints when departed-head peers need re-evaluation). Only subscribe to event types that downstream consumers actually inspect.
- **Keep privilege boundaries intact.** Never collapse across a secret, `environment`, or untrusted-vs-trusted checkout boundary solely to save a hop.

## Triggers and scheduled hygiene

- **Use `pull_request` instead of path-filtered `push` on `pr/**` branches.** On `push`, GitHub evaluates `paths:` against `event.before..event.after`; whenever a contributor rebases a PR branch onto `dev` and force-pushes, that diff includes unrelated commits recently merged into `dev` and false-positively triggers every path-filtered `pr/**` workflow across unrelated PRs. Use `pull_request` with `branches: [dev]` and `paths:` (checking out `${{ github.event.pull_request.head.sha || github.sha }}`) so path filtering uses the PR's merge-base diff and ties cleanly to PR cancellation. Any workflow that must trigger on `push` to `pr/**` must set `concurrency:` with `cancel-in-progress: true`.
- **Keep schedules proportionate and green.** Do not schedule background maintenance more often than every 6 hours without an explicit need. Fix or pause any scheduled workflow that fails repeatedly instead of burning daily runner minutes on known broken jobs.

## Enforcement

Run `python tools/check-workflow-hygiene.py` before opening or updating any PR that touches `.github/workflows/`. It checks:

1. Every `pull_request` and `pr/**`-`push` workflow declares `concurrency:` with PR cancellation enabled (outside explicitly documented serialized allowlist entries).
2. No `pull_request` or `pr/**`-`push` workflow defines path-filtered `push` on `pr/**`.
3. Every specialized `pull_request` workflow (outside core `ci.yml` / `pr-signal.yml`) declares narrow `paths:` scoping and does not match whole-tree catch-all globs (`plugins/**`, `libs/**`, `services/**`, `worktree-manager/**`, `fleet-manager/**`, `**`).
4. Every `astral-sh/setup-uv` step in a `pull_request` or `pr/**`-`push` workflow explicitly sets `with.enable-cache` (`true`, or explicit `false` for cold-cache tests), and no PR job sets a literal `timeout-minutes > 60`.
5. No `pull_request` or `pr/**`-`push` workflow defines more than 12 expanded jobs, more than 4 `macos-*` jobs, or an ungated dynamic `fromJson(...)` matrix without per-job `if:` gating tied to a change-detection job.
6. No `schedule` workflow runs more frequently than every 6 hours outside the allowlist.
