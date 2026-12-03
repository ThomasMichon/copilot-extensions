# Keep the harness current

After bootstrap, keep each machine current with the harness's full repository
update, `<repo> update --auto` for unattended runs: the control repository's
per-project launcher, deployed when the repo is adopted (SKILL.md section 2; for example
`my-control-harness update --auto`). It refreshes every enabled plugin payload,
reconciles runtimes and services, and fast-forwards managed anchors in one
pass, so components stay on versions released and tested together. Prefer it
to per-component updates (see CONTRIBUTING.md, "The canonical deploy is a
single unified command").

Afterwards, repair each component that failed to update through its own owner
(the component's setup skill, or `agent-worktrees:repairing-worktrees` for
worktree state), then re-run the full update to confirm. Unattended retries,
including this post-repair rerun, must retain `--auto` so automatic-update holds
remain effective. Reserve bare `<repo> update` for an explicitly requested
manual update; never drop `--auto` to get past a hold.

The `agent-roles:maintain-agent-infrastructure` role runs this on a regular
cadence; an adopter's adapter names the exact command, cadence and update
window.
