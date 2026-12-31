# Local Marketplace Source Redirection — Vision

- **Subject:** Checkout-local selection of directory-backed marketplaces.
- **Scope:** leaf (child of [agent-worktrees](../README.md))
- **Status:** Active
- **Last revised:** 2026-12-31
- **Reality docs:** [Local marketplace redirection](../../../../docs/local-marketplace-redirection.md)

## Purpose & Intent

Projects can use a locally installed marketplace without hard-coding machine paths into shared settings. The existing remote declaration remains the portable source of truth.

## Concepts & Components

- **Machine-local registry:** Installers register local marketplace directories under stable IDs in ordinary machine-local files, outside Copilot state and Git checkouts. A stable path can point to the active generation without a policy edit.
- **Portable policy:** A project selects which declared remote marketplace to redirect and how to behave when the local source is missing. It names a registry ID, not a local path.
- **Checkout ownership:** A separate machine-local ledger records exactly what the tool wrote for each checkout settings file and marketplace alias. The generated setting contains only native Copilot data.

## Features

### Rewrite existing declarations only

A redirect matches an existing, unpinned GitHub declaration by repository identity, independent of case and alias. It does not inject a marketplace or change an explicit commit or ref pin.

### Project into paired checkouts by default

By default, a paired harness uses the resolved local directory for a matching knowledge marketplace. The path and plugin selections stay in its untracked settings; they do not become part of the shared harness. Repositories can opt out to keep the marketplace and the plugins that name it in the knowledge checkout only. Opting out also retires previous personal contributions for those entries.

## Behaviors

### Missing sources and exact ownership

The default is to retire a stale, tool-owned override so the remote declaration takes effect again. A policy can instead require a structured failure with no settings changes. A tool can update or remove only its own exact values; it must preserve operator edits and other contributors' settings.

### Compatible evolution

Versioned registry entries preserve unknown additive fields and reject unsupported versions. Redirection coexists with promoted-footprint overrides and their existing ownership records.

## Non-Goals / Boundaries

- No installation, fetching, or copying of marketplaces.
- No global Copilot configuration edits or checkout path changes in shared settings.

## See Also

- Parent vision: [agent-worktrees](../README.md)
- Configuration contract: [Local marketplace redirection](../../../../docs/local-marketplace-redirection.md)
