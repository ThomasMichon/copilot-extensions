---
name: diagnosing-copilot-extensions
description: >
  Diagnoses installed copilot-extensions payloads, commands and services.
  Identifies artifact ownership, separates canonical installer-equivalent
  repair from prohibited runtime-code patches, and verifies consumers.
  Covers failed/refused update subtasks and stale operational state without
  erasing preserved state or activating optional services.
  Trigger phrases include:
  - 'agent-worktrees not found'
  - 'agent-bridge not responding'
  - 'plugin update did nothing'
  - 'already at latest but stale'
  - 'skill not loading'
  - 'binstub missing'
  - 'command not found'
  - 'mcp tools unavailable'
  - 'diagnose copilot-extensions'
  - 'reset copilot extensions'
  - 'should I patch this myself'
  - 'hotfix a plugin locally'
  - 'work around a copilot-extensions bug'
---

# Diagnosing copilot-extensions

Something's wrong with a deployed plugin. **Diagnose before remediating** — an
error names a symptom, not a root cause. Read the literal error, form a
hypothesis, gather evidence, and only then act. For an idempotent step a single
retry is a fine first move; never force-deploy or kill a process on a hunch.

For any external-service outage attribution, bring the
[provider bulletin and scoped evidence](../../references/external-service-outages.md)
in the operator-facing report. Without a matching receipt, label the suspected
provider cause unconfirmed rather than presenting it as an outage.

## Identify the owner; repair artifacts, never monkey-patch code

This is the primary purpose of this skill, and it binds **every** consumer of
the suite, whether or not they ever contribute:

1. **Resolve ownership and desired state.** Identify the addressed installation,
   authentic selected release/profile, configuration and exact command binding.
   Use the source-owned
   [footprint reference](https://github.com/ThomasMichon/copilot-extensions/blob/main/docs/installation-footprint.md)
   (`docs/installation-footprint.md` in a resolved source checkout) for variants
   and the failure → subtask → artifact → verification map. A familiar path or
   process name is not ownership; the inventory is not exhaustive.
2. **Use the official owner first, then complete authorized repair.** If update
   fails, refuses, or cannot perform a subtask it normally attempts or is
   expected to complete, **any installer-equivalent subtask within the existing
   repair scope may be restored**: configuration, binstubs/generated launch
   assets, central daemons/tasks, doctorable worktree state, footprint folders/
   junctions and stale operational guards. Prefer authentic payload/shared
   installer subtasks or standalone helpers; when unavailable, reconstruct only
   the canonical artifact proven by the selected authentic template/schema and
   resolved inputs, under the owner's exclusion/conditional-publication boundary.
   Preserve before-state and verify the canonical reader and actual consumer.
   Missing installer capability is not a blanket denial of operational repair.
3. **Never monkey-patch runtime package code or shipped templates.** Exact
   regeneration of generated launcher/template output is artifact repair, not
   code monkey-patching. Do not modify package logic, invent a custom footprint
   or repair a completed immutable environment in place. Real code defects need
   source contribution and authentic replacement. **Operational lock state is
   also different from code:** use
   `agent-conduct-guidance:recovering-operational-locks` for approved,
   evidence-bound quarantine/hand-edits or bypasses with exclusion, recomparison/
   CAS and receipts. Do not restore a categorical official-CLI-only restriction.
4. **Preserve independent gates and state.** This does not grant privileges,
   change selected source/feed policy, waive authentic-input/incoming-health
   checks, capture foreign session/state, stop session hosts/keepers or protected
   forwards, or activate optional services. Keep configuration, credentials,
   repositories/worktrees, sessions and databases. Verify the whole requested
   incoming set and all current pointers/registrations; queued work or a dead-PID
   receipt is not success. Old recovery/ZDD and final central retirement are
   independent, best-effort work under the
   [replacement goal](https://github.com/ThomasMichon/copilot-extensions/blob/main/visions/installer/README.md#authoritative-runtime-replacement),
   not manual-update permission gates. Report actual blockers precisely.

For a genuine code defect:
   - **Report and offer to file at the established tracker destination.**
     Obtain reporting authority before publication. Keep the report generic:
     no credentials, identifying paths, private links or downstream context.
     Dependency ownership does not redirect an established destination.
   - **Replace from authentic source** if the deployed software is stale or
     corrupted, through authorized update or the canonical repair boundary above.
   - **Do not start a source contribution to unblock another product's task.**
     Treat this suite's source as frozen unless the operator explicitly assigns
     that work. A separate source-change request follows the repository's own
     `CONTRIBUTING.md`, with or without the optional maintainer plugin.
     Do not wait for an upstream review, merge, promotion or rollout. Continue
     independent task work or return the exact unrecoverable blocker.

## Where things live

Check `~/.copilot-extensions/install-footprint` first (`new` selects the
unified application footprint; missing or `legacy` keeps legacy `~/.agent-*`
roots).

| What | Path |
|------|------|
| **New application footprint (primary)** | `~/.copilot-extensions/apps/<app>/` (`versions/<slot>/.venv/`, `current-version`, durable `state/` outside slots), suite registry under `~/.copilot-extensions/registry/` (`config.yaml`, `repos.yaml`, `projects.yaml`, `footprint.json`), `maintenance.json`, `footprint-migration/`, `killswitches.yaml` |
| **Promoted install-source override (optional)** | Bootstrap `--promoted-footprint` / `-PromotedFootprint` > env `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` > `~/.copilot-extensions/promoted-footprint-override.json` (never under `~/.copilot/`); constant-target local root `<root>/{apps,wheels,source,marketplace,install-source.json,promoted-footprint.json}` with sibling rollback backups `<parent>/.<output>.backups/` and lease `<parent>/.<output>.rw.lock` |
| **Pure-schema marketplace overlay** | Untracked, git-excluded `<checkout>/.github/copilot/settings.local.json` (zero non-Copilot keys) pointing `extraKnownMarketplaces.copilot-extensions` to `<root>/marketplace`, with ownership provenance in `~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json` |
| Shared in-place Worktrees files | `~/.agent-worktrees/control-plane-providers.d/` and `~/.agent-worktrees/accounts.yaml` (stay in place on both new and legacy footprints) <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Legacy runtime roots (unmigrated hosts) | `~/.agent-*` and `~/.worktree-manager/` when `install-footprint` is unset or `legacy`; migrated hosts retain `~/.<app>/bin/resolve-runtime.{ps1,sh}` forwarding shims for pre-switch sessions <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Installed plugin payloads | `~/.copilot/installed-plugins/<marketplace>/<plugin>/` (`copilot-extensions` for this suite; zero non-Copilot files belong under `~/.copilot/`) |
| Installed plugin manifests | Default Copilot layout: `<plugin-root>/plugin.json` directly at the resolved payload root (`~/.copilot/installed-plugins/<marketplace>/<plugin>/plugin.json`, Windows `<home>\.copilot\installed-plugins\<marketplace>\<plugin>\plugin.json`). Alternative layout: `<plugin-root>/.claude-plugin/plugin.json`, only when that directory is actually present in another repository or plugin layout. Derive `<plugin-root>` from installation evidence; do not append guessed subdirectories. |
| **Source checkout** | For authorized source research, running `tools/runtime_smoke_test.py`, or an explicit contribution, resolve it with `agent-worktrees related resolve copilot-extensions`. Resolution is not edit authority and is not required merely to offer a failure report. <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Public `PATH` binstubs | `~/.local/bin/worktree-manager`, `~/.local/bin/agent-*`, and per-project `~/.local/bin/<repo>` (`.ps1` primary + `.cmd` fallback on Windows) <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Enablement | Effective user/repo Copilot settings (`enabledPlugins` / `extraKnownMarketplaces`); ordinary payload loading and user-level session-extension activation have distinct gates in `docs/installation.md` |
| Catalog | `.github/plugin/marketplace.json` in the repo |

## Symptom → cause → action

| Symptom | Likely cause | Action |
|---------|--------------|--------|
| Commands or `worktree-manager` resolve the **wrong footprint** after migration | Stale `WORKTREE_MANAGER_ROOT` / `WORKTREE_MANAGER_ENGINE_ARGV` env pins, unexpected `~/.copilot-extensions/install-footprint`, or missing legacy forwarding shims | Clear `WORKTREE_MANAGER_ROOT` and `WORKTREE_MANAGER_ENGINE_ARGV`, confirm `~/.copilot-extensions/install-footprint` (`new` vs `legacy`), check `worktree-manager footprint migrate --status`, and verify `~/.<app>/bin/resolve-runtime.{ps1,sh}` on migrated hosts. |
| Update **refuses a raw source checkout** (`dev`, PR branch, or `.changefiles/`) | Raw source footprints are never valid install-sources | Install from promoted `main` or promote the committed ref locally via `python3 tools/local_promoted_footprint.py --source-checkout <checkout> --commit <ref> --output <root>` and select `<root>` via `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` or `~/.copilot-extensions/promoted-footprint-override.json`. |
| Local promotion fails closed with **`.local-promotion-in-progress.json`** or bad promoted candidate | An earlier constant-target mirror was interrupted, or the latest promoted candidate regressed | Re-run `python3 tools/local_promoted_footprint.py` cleanly, or restore a prior backup transactionally with `python3 tools/local_promoted_footprint.py --restore <backup-dir> --output <root>` (never delete `.local-promotion-in-progress.json` without restoring a valid target), then re-run `<repo> update` and `python3 tools/runtime_smoke_test.py`. |
| **Local marketplace overlay stale / missing** or still pointing to a retired local override | `<checkout>/.github/copilot/settings.local.json` drifted from the active override or wasn't retired after removing the override | Run `agent-worktrees refresh-promoted-overlays --json` to reconcile all managed anchors and active worktrees without touching committed `.github/copilot/settings.json`. |
| **Disk growth** from local promotion backups, retired legacy generations, or orphaned staging dirs | Unpruned `.<output>.backups/`, retired `generations/<id>`, or orphaned `.<output>.{staging,backup}-*` siblings | Run `python3 tools/local_promoted_footprint.py --prune-only --output <root>` (using `--protect-backup`, `--retain-backups`, `--protect-generation` as needed; respects active `.rw.lock` footprint leases and live-session generation leases). Schedule pruning alongside promotion. |
| `copilot plugin update` says **"already at latest"** but the code is stale | Release metadata or selected payload may be stale | Compare selected release (or local `promoted-footprint.json`) and deployed metadata. Use authorized recovery if available; otherwise report the discrepancy. Do not start a version-bump PR during another task. |
| `plugin update` **succeeded** but the runtime behaves unchanged | Payload refreshed, **runtime not redeployed** — the CLI's "updated" message is payload-only | Use the unified deploy path: `<repo> update` on the machine, where `<repo>` is the harness project binstub (for example `my-project update`; `worktree-manager update` or `agent-worktrees update` when no project binstub exists). If the payload/runtime have the same version but content drift is suspected, use `<repo> update --force`. Per-plugin `install.*` / `init.*` is only for standalone/legacy recovery. <!-- marketplace-isolation: allow deployment-management --> |
| `agent-worktrees` / `agent-bridge` **command not found** | Runtime not installed, `~/.local/bin` not on PATH, or an earlier PATH entry shadows the binstub | Check `Get-Command agent-worktrees -All` / `which -a agent-worktrees`; ensure `~/.local/bin` wins; run `<repo> update` (or `install/new-footprint/bootstrap.{sh,ps1}` on a fresh new-footprint machine; `worktree-manager/bootstrap.{sh,ps1}` remains intact for legacy hosts). <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| A **skill won't load** in a session | Plugin not enabled, repository not trusted, stale `settings.local.json` overlay, or session not restarted | Confirm effective enablement/trust (and run `agent-worktrees refresh-promoted-overlays` if using a local promoted footprint), then **restart the session**. Ordinary skill loading does not require experimental mode; session extensions have a separate activation gate. |
| **agent-bridge not responding** | Service not running, stale routing table, or client assuming an old fixed port | `agent-bridge status --json` (resolves the live dynamic port and reports `worktree_record_writer.installation_root` under `apps/agent-worktrees` on the new footprint); use `<repo> update` / `agent-bridge status` evidence before restarting. On POSIX check the user service; on Windows check the current user-mode lifecycle or legacy scheduled task if installed earlier. <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Bridge runs but a **remote send fails** | SSH transport, not the bridge | Test the SSH alias directly; check topology with `agent-bridge machines` / `agent-bridge agents`; fix the alias/key before touching the service. <!-- marketplace-isolation: allow deployed-runtime-diagnostics --> |
| Windows: **two `python.exe` processes**, or a base-interpreter path, looks rogue | A normal stdlib-venv launcher/base-worker pair may represent one logical daemon | Correlate native parent/child identities, selected flat/nested environment, `pyvenv.cfg` and owning service record. Neither process count nor base path proves duplication; see the footprint reference and Bridge's split-brain guidance. |
| **MCP tools unavailable** in a sub-agent | agent-mcp bridge not wired / not ready | Verify the agent's `mcp-servers` entry and the `agent-mcp` bridge config; honor the MCP-readiness pattern (report unavailability, fall back to CLI). |
| Runtime seems **half-upgraded / corrupt** | Interrupted install, incomplete versioned slot, or same-version drift | Use authorized `<repo> update --force`; if it fails/refuses, follow the footprint reference's owning subtask and canonical repair boundary. Preserve durable state; never erase `~/.copilot-extensions/` or a legacy runtime root wholesale. |
| Official update/repair **cannot finish an installer subtask** | Missing legacy command, damaged generated artifact, or stale operational guard | Restore that authorized subtask through authentic owner helpers or proof-bound canonical artifact reconstruction. Verify the original requested operation and run `tools/runtime_smoke_test.py`. |

## Diagnostic commands

Start with the standalone, zero-install smoke test from a local
`copilot-extensions` checkout root (stdlib-only Python 3.9+, `<=5 min`, works
even when `worktree-manager` is broken; add `--ssh <alias>` to stream and
verify a remote host without a remote checkout):

```bash
python3 tools/runtime_smoke_test.py --json
```

Complement with footprint, selector, and component reads:

```bash
cat ~/.copilot-extensions/install-footprint 2>/dev/null || echo "(unset -> legacy)"
cat ~/.copilot-extensions/promoted-footprint-override.json 2>/dev/null || true
cat ~/.copilot-extensions/maintenance.json 2>/dev/null || true
worktree-manager --version && worktree-manager footprint migrate --status
copilot plugin list                          # what's installed + enabled
agent-worktrees --version && agent-worktrees status # marketplace-isolation: allow deployed-runtime-diagnostics
agent-bridge version && agent-bridge status  # marketplace-isolation: allow deployed-runtime-diagnostics
agent-codespaces version                     # marketplace-isolation: allow deployed-runtime-diagnostics
agent-mcp status                             # marketplace-isolation: allow deployed-runtime-diagnostics
```

Update/force/restore/prune are mutations, not diagnostic reads, and require
the existing update/repair authority.

Compare the admitted promoted install-source, delivered payload,
completed/selected runtime slot (`apps/<app>/current-version` or legacy
`current-version`) and actual running generation separately. When checking an
installed payload's version, read `plugin.json` directly at the resolved
Copilot payload root (`~/.copilot/installed-plugins/<marketplace>/<plugin>/plugin.json`)
and check `<plugin-root>/.claude-plugin/plugin.json` only when that alternative
layout is actually present; derive the root from installation evidence rather
than guessing extra directory segments. A deployed `plugin.json` comparison
alone cannot establish whole-installation currency.

## Reset is not state-preserving repair

To revert a migrated machine from the new application footprint back to legacy
`~/.<app>/`, use `worktree-manager footprint migrate --rollback`
(`docs/footprint-migration.md`) rather than removing files manually.
Source-checkout `tools/reset.ps1` / `tools/reset.sh` are limited destructive
recovery tools, not universal repair or clean-install-equivalence helpers.
Inspect their current implementation and removal scope before any separately
authorized reset. Do not use them as the fallback for an ordinary repair that
must preserve configuration, credentials, sessions, databases and connectivity.
Never delete `~/.copilot-extensions/` or a whole runtime root, traverse a
junction for recursive cleanup, kill by process name, or remove managed
worktrees manually.

## Reference

`docs/new-footprint-bootstrap.md` (new-footprint onboarding & local promoted
footprints), `docs/footprint-migration.md` (legacy-to-new migration &
rollback), `docs/architecture.md` (runtimes, ports, payload/runtime split),
`docs/install-contract.md` (the runtime-plugin contract), and each plugin's own
`docs/getting-started.md`; the
[footprint and repair reference](https://github.com/ThomasMichon/copilot-extensions/blob/main/docs/installation-footprint.md#installer-equivalent-repair)
owns the inventory and repair decision map. Source code/template changes
continue through `contributing-to-copilot-extensions`; canonical operational
artifact repair does not require pretending it is a source-code contribution.
