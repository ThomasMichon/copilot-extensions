# MCP Bridge (`agent-mcp`) - Vision

- **Subject:** Config-driven stdio/HTTP/CLI MCP bridging, per-repository adapter
  ownership, machine-hoisted Vault integration, and sanitized invoking-Copilot
  `PATH` propagation
- **Scope:** leaf (plugin vision; child of [Plugin Services](../../plugin-services/README.md))
- **Status:** Active
- **Last revised:** 2026-12-16
- **Reality docs:** [`plugins/agent-mcp/README.md`](../../../plugins/agent-mcp/README.md) ·
  [`plugins/agent-mcp/docs/configuration.md`](../../../plugins/agent-mcp/docs/configuration.md) ·
  [`plugins/agent-mcp/docs/session-generation.md`](../../../plugins/agent-mcp/docs/session-generation.md)

## Purpose & Intent

`agent-mcp` lets agents and repositories wrap upstream MCP servers (HTTP, stdio,
or CLI-backed) behind one portable, config-driven local stdio bridge that
injects host credentials on demand, applies optional tool filters and
decorators, and shares a resident multiplexer without leaking secrets into
session environments or losing caller repository context.

Because MCP bridges are invoked from both repository-scoped definitions (in a
repository checkout or directory marketplace) and machine-hoisted definitions
(at user or machine scope across repositories), `agent-mcp` preserves the exact
originating ownership boundary of every bridge declaration and propagates a
sanitized `PATH` from the invoking Copilot launch into the bridge and its
credential helpers.

## Concepts & Components

- **Bridge declaration:** A portable configuration naming an upstream transport,
  credential injectors, optional overlays, and decorators.
- **Owner repository (`owner_repo`):** The explicit owning repository identity
  associated with a repository-originated MCP bridge declaration, distinct from
  machine-hoisted declarations that belong to no single repository.
- **Per-repository adapter duplication:** Allowing distinct repositories to
  declare and materialize independent MCP adapters even when bridge names
  overlap, rather than collapsing them into one ambiguous global adapter.
- **Machine-hoisted MCP definitions:** Machine- or user-scoped MCP bridge
  definitions that operate outside any single repository and may call bare
  `agent-vault` commands resolved against the machine's configured default
  vault.
- **Sanitized inherited `PATH`:** The trusted subset of the invoking Copilot
  launch's `PATH` propagated into `agent-mcp`, its spawned upstream servers, and
  credential-minting child commands such as `agent-vault`, excluding relative,
  workspace-local, and broadly writable entries.
- **Resident multiplexer (`serve`):** An optional, losable local daemon hosting
  warm upstream sessions and attached client pipelines while preserving
  per-caller ownership, repository context, and sanitized execution environment.

## Features

### owner-repo-tracked-mcp-adapters

Every repository-originated MCP bridge declaration tracks its owning repository
explicitly. When multiple repositories declare or reference MCP bridges —
including bridges with the same logical name — `agent-mcp` duplicates and keys
adapters per repository across bridge resolution, resident multiplexing, and
materialization so each repository's context (configuration, vault bindings,
overlays, and working boundaries) is preserved without cross-repo collision or
silent context loss.

### machine-hoisted-default-vault-resolution

Machine-hoisted MCP definitions that do not belong to a specific repository
execute repository-independently (never inheriting an incidental caller CWD
checkout's vault configuration) and may use bare `agent-vault` credential
commands. Those invocations resolve against the machine's configured default
vault per
[Vault Service](../../vault/README.md#footprint-registry-and-multi-repo-scope),
allowing hoisted bridges to authenticate reliably from any session directory
while failing closed when no default vault is configured and multiple opted-in
repositories compete.

### sanitized-copilot-path-propagation

When Copilot launches `agent-mcp`, the invoking launch's `PATH` is propagated
through `agent-mcp` — including across the thin forwarder to a resident
multiplexer — into spawned upstream servers and credential helpers (such as
`agent-vault`, `uv`, `uvx`, and language runtimes). Before propagation, untrusted
path segments are filtered out: empty or relative entries (such as `.`),
directories inside the active workspace or repository checkout, and broadly
writable directories are never inherited onto child `PATH`.

### config-driven-bridging-and-multiplexing

One declarative configuration format wraps HTTP, stdio, and CLI upstreams with
host-side credential injection, composable tool decorators, machine-local
overlays, and an optional resident multiplexer that degrades cleanly to direct
in-process bridging whenever the resident host is unavailable or caller context
requires direct execution.

## Behaviors

### preserve-owner-repo-context

A bridge originating in a repository never drops or swaps its owning repository
context when routed through a shared resident host, launched from another
working directory, or co-resident with another repository's bridge of the same
name.

### fail-closed-on-ambiguous-hoisted-vault

A machine-hoisted MCP definition invoking bare `agent-vault` resolves only to an
explicitly configured machine default vault (or a single unambiguous opted-in
repository). When multiple repositories compete and no machine default vault is
configured, credential acquisition fails closed with a clear diagnostic rather
than guessing a repository's vault.

### untrusted-path-entries-excluded

Propagating the invoking Copilot launch's `PATH` never admits relative path
entries, workspace/repository directories, or broadly writable directories into
`agent-mcp` or its credential-helper subprocesses. Tool resolution stays
reliable without turning repository checkouts or shared temp folders into
executable-hijacking surfaces.

### secrets-never-enter-client-environment

Acquired credentials are injected strictly at the upstream boundary (HTTP
headers or scoped child environment) and never leak into the calling agent's
environment, IPC logs, or client-visible error details.

## Non-Goals / Boundaries

- Not a credential store, vault authority, or interactive authentication UX
  (owned by [Vault Service](../../vault/README.md)).
- Not a custom-agent authoring policy or delegation planner.
- Not a blind full-environment passthrough from untrusted workspaces into shared
  resident daemons.
- No pinned wire format, port number, or rollout sequence in this intent
  document.

## See Also

- Parent vision: [Plugin Services](../../plugin-services/README.md)
- Credential authority: [Vault Service](../../vault/README.md)
- Machine state & footprint doctor: [Machine State and Maintenance](../agent-machines/README.md)
- Reality docs: [`plugins/agent-mcp/README.md`](../../../plugins/agent-mcp/README.md) ·
  [`plugins/agent-mcp/docs/configuration.md`](../../../plugins/agent-mcp/docs/configuration.md) ·
  [`plugins/agent-mcp/docs/session-generation.md`](../../../plugins/agent-mcp/docs/session-generation.md)
