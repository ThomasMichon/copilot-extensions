# Local marketplace source redirection

Use a redirect when a checkout already declares a GitHub marketplace but should use an installed directory on this machine. A redirect never installs a marketplace, adds an undeclared marketplace, or changes the shared declaration.

## Register an installed marketplace

The installer owns `~/.copilot-extensions/local-marketplaces.d/<id>.json`. Put the registry outside `~/.copilot/` and outside all Git checkouts.

```json
{
  "schemaVersion": 1,
  "id": "example-suite-local",
  "path": "/path/to/local/marketplace",
  "owner": { "installer": "example-installer", "suiteId": "example-suite" },
  "updatedAt": "2026-01-01T00:00:00.000Z"
}
```

The registry directory and each drop-in must be ordinary filesystem entries, not symbolic links or junctions. The filename stem must equal `id`, which matches `^[a-z0-9][a-z0-9-]{0,63}$`. The `path` must be absolute and resolve to an existing directory with a valid marketplace catalog, such as `.github/plugin/marketplace.json` or `.claude-plugin/marketplace.json`. The shared locator checks the native Copilot location first. If that catalog is malformed, the source is invalid; the resolver does not try a lower-priority manifest. The path itself can be a symbolic link or junction to the active generation. Version 1 accepts unknown additive fields without changing the drop-in. Other schema versions are not supported.

## Opt in from a project or knowledge repository

Add `.copilot-extensions/agent-worktrees/marketplace-redirects.yaml` to the checkout:

```yaml
schema_version: 1
redirects:
  - id: example-suite-local
    match:
      source: github
      repo: example-org/example-suite
    target:
      local_source_id: example-suite-local
    mode: rewrite-existing
    compose_to_paired_harness: true
    on_missing: preserve-remote
```

`rewrite-existing` is the default and only mode. It matches by case-insensitive `owner/repo`, not by the alias in `extraKnownMarketplaces`. It skips any explicit `sha` or `ref` and preserves overrides already in native `settings.local.json`. A policy may contain multiple rules, but rule IDs and matched repositories must be unique.

With the default `compose_to_paired_harness: true`, composition resolves the matching marketplace independently on this machine and projects its directory and enabled plugins into the paired harness's untracked settings. It does not change committed harness settings or replace a harness operator's local marketplace choice. Set the option to `false` to exclude the matching marketplace and every plugin entry that refers to its alias, even if an operator directory override hides the matching portable declaration. A pinned GitHub override remains eligible for ordinary composition. Otherwise, composition respects the knowledge checkout's operator-owned directory overrides. Recomposition retires previous personal entries without changing independent harness settings or operator edits, and refuses to retire directory contributions in a Git-tracked `settings.local.json`.

## Refresh and fallback

Checkout overlay sync applies a matching redirect during regular worktree and paired-checkout operations. To refresh a specific checkout, run `agent-worktrees refresh-promoted-overlays --checkout <path> --json`. A managed sweep without `--checkout` discovers checkouts when the machine has a registry, an active promoted-footprint override, or an overlay ledger to reconcile.

Direct sync writes `extraKnownMarketplaces.<alias>` in `<checkout>/.github/copilot/settings.local.json` as a directory source with the resolved path. If the catalog name differs from the alias, both direct sync and composition set `source.manifestName` so `plugin@alias` still resolves. Both recheck Git protection even when the directory value is unchanged. Paired composition can reuse a successful check in the same process while the Git index and ignore files stay unchanged. Both operations can restore a missing exclude rule, but refuse tracked settings or a path that remains non-ignored. Ownership is stored per settings file and alias in the existing `~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json` ledger. An active promoted-footprint override retains precedence for its own alias.

If a source is missing or invalid, `preserve-remote` reports the reason. Direct sync retires only an exact tool-owned override and removes `settings.local.json` if that leaves it empty. Paired composition falls back to the portable GitHub declaration. A matching `on_missing: fail` rule blocks launch when the required source cannot be prepared or its paired projection cannot be written safely. An unreadable or invalid redirect policy also blocks launch; it does not authorize retirement of existing settings. Optional overlay repairs remain best-effort. Admission checks new worktrees, existing worktrees, base checkouts, and their paired knowledge checkouts, including anchors and launches that defer guidance projections. If allocation already finished, fix the source and use the existing worktree instead of repeating New. The reconciler never edits installer-owned drop-ins.
