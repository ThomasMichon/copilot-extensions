# Keep the harness current

After bootstrap (on either the new `~/.copilot-extensions/apps/<app>/`
footprint or the legacy `~/.<app>/` footprint), keep each machine current with
the harness's full repository update, `<repo> update --auto` for unattended
runs: the control repository's per-project launcher, deployed when the repo is
adopted (SKILL.md section 2; for example `my-control-harness update --auto`).
It refreshes every enabled plugin payload, reconciles runtimes and services
from the selected **promoted footprint** (promoted `main` release or an
opted-in local promoted footprint via `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`
or `~/.copilot-extensions/promoted-footprint-override.json`), and fast-forwards
managed anchors in one pass, so components stay on versions released and tested
together. Prefer it to per-component updates (see CONTRIBUTING.md, "The
canonical deploy is a single unified command").

After updating, verify the installed runtime footprint from a local
`copilot-extensions` checkout root with the zero-install smoke test (`<=5 min`):

```bash
python3 tools/runtime_smoke_test.py --project <repo> --json
```

For machines consuming a **local promoted footprint**:
- **Rollback a failed candidate:**
  `python3 tools/local_promoted_footprint.py --restore <backup-dir> --output <root>`,
  then re-run `<repo> update` and `python3 tools/runtime_smoke_test.py`.
- **Keep disk usage bounded:** run
  `python3 tools/local_promoted_footprint.py --prune-only --output <root>` on
  the same schedule as promotion (pass `--protect-backup` / `--retain-backups`
  / `--protect-generation` to protect the last-known-good rollback slot).
- **Reconcile local marketplace overlays:** run
  `agent-worktrees refresh-promoted-overlays` if managed checkouts'
  `.github/copilot/settings.local.json` need refreshing or retirement.

Afterwards, repair each component that failed to update through its own owner
(the component's setup skill, `copilot-extensions-harness:diagnosing-copilot-extensions`,
or `agent-worktrees:repairing-worktrees` for worktree state), then re-run the
full update to confirm. Unattended retries, including this post-repair rerun,
must retain `--auto` so automatic-update holds remain effective. Reserve bare
`<repo> update` for an explicitly requested manual update; never drop `--auto`
to get past a hold.

The `agent-roles:maintain-agent-infrastructure` role runs this on a regular
cadence; an adopter's adapter names the exact command, cadence and update
window.
