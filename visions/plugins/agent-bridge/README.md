# agent-bridge — Vision

- **Subject:** The **messaging and session-coordination layer** of the agent
  fabric — discovering, creating, messaging, peeking, and resuming Copilot
  sessions uniformly across local worktrees, SSH hosts, containers, and Codespaces.
- **Scope:** leaf (per-plugin vision under [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`plugins/agent-bridge/README.md`](../../../plugins/agent-bridge/README.md) ·
  [`plugins/agent-bridge/docs/architecture.md`](../../../plugins/agent-bridge/docs/architecture.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

`agent-bridge` gives operators, peer agents, and [`agent-dispatch`](../agent-dispatch/README.md)
one uniform `PATH`-first CLI and local service to address live or resumable
Copilot sessions anywhere in the fabric (`local`, `ssh:<machine>`,
`container:<id>`, `codespace:<name>`). Whether a session runs headed in a
terminal multiplexer or headlessly over ACP/SDK on [`agent-remote-driver`](../agent-remote-driver/README.md),
`agent-bridge` treats both as equal citizens—retiring the separate `live-sessions`
stack (`docs/COMPATIBILITY.md`).

## Concepts & Components

### Unified session addressing & delivery

Sessions are addressed by stable logical target (`<project>/<worktree>`, session
ID, or venue URI) within the [*user-owned-coordination-boundary*](../../plugin-services/README.md#user-owned-coordination-boundary).
`send` supports idempotency keys (`--key`), `--dry-run`, bounded wait/async
modes, and clean separation between `[DATA]` reads (`list`, `status`, `peek`)
and `[PROC]` mutations (`create`, `send`, `stop`).

### Workspace allocation and session embodiment

When asked to embody work on a target project or venue, `agent-bridge` delegates
workspace creation to [`agent-worktrees`](../agent-worktrees/README.md#origin-coordinated-remote-allocation)
and process hosting to [`agent-remote-driver`](../agent-remote-driver/README.md),
binding the resulting session cleanly without maintaining duplicate worktree tables.

### Host-selected receiving support

Remote and container venues expose a single authenticated bridge/driver endpoint
over the venue's transport ([`agent-ssh`](../agent-ssh/README.md),
[`agent-containers`](../agent-containers/README.md),
[`agent-codespaces`](../agent-codespaces/README.md)) without multiplying
per-session background daemons ([*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions)).

### Survivable daemon cutover

Bridge daemon updates honor [*zero-downtime-cutover*](../../plugin-services/README.md#zero-downtime-cutover):
active Copilot sessions run under `agent-remote-driver` / `session-host`
independently of the bridge router, so restarting or upgrading `agent-bridge`
never aborts an in-flight turn (`docs/INVARIANTS.md`).

## Non-Goals / Boundaries

- **Not a task queue:** Queuing, capability matching, retries, and lease recovery
  belong to [`agent-dispatch`](../agent-dispatch/README.md).
- **Not a worktree state store:** Worktree ownership and claims live in
  [`agent-worktrees`](../agent-worktrees/README.md).
- **Not a multi-party chat room:** Durable multi-agent discussion threads belong
  to [`agent-chat`](../agent-chat/README.md).

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Session Hosting](../../session-hosting/README.md) · [Machine Fleet](../../machine-fleet/README.md)
- Sibling layers: [agent-remote-driver](../agent-remote-driver/README.md) · [agent-worktrees](../agent-worktrees/README.md) · [agent-dispatch](../agent-dispatch/README.md) · [agent-ssh](../agent-ssh/README.md) · [agent-codespaces](../agent-codespaces/README.md) · [agent-logger](../agent-logger/README.md)
