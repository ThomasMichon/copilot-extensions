# agent-ssh — Vision

- **Subject:** The **SSH mesh connectivity layer** of the agent fabric —
  deriving, verifying, and maintaining named `~/.ssh/config` host fragments and
  pluggable tunnel transports without breaking static break-glass SSH access.
- **Scope:** leaf (per-plugin vision under [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`docs/architecture.md`](../../../docs/architecture.md) ·
  [`plugins/agent-ssh/README.md`](../../../plugins/agent-ssh/README.md) ·
  [`docs/INVARIANTS.md`](../../../docs/INVARIANTS.md)

## Purpose & Intent

`agent-ssh` turns a declarative machine roster (`machines.yaml`) into verified,
alias-addressed SSH profiles (`ssh <machine>`) that `agent-bridge`,
`agent-remote-driver`, and human operators share. Direct LAN/VPN paths and
tunnel transports (e.g., devtunnels) compose behind stable machine aliases while
honoring [*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions).

## Concepts & Components

- **Fragment-isolated `~/.ssh/config` emission:** Generated profiles live in
  included drop-in fragments (`emit-profile`, `refresh-mesh --dry-run`),
  preserving hand-authored static `~/.ssh/config` entries so break-glass SSH and
  `sshd` survive even if the `copilot-extensions` toolkit is uninstalled
  ([connectivity survives supporting suite removal](../../plugin-services/disposable-runtimes/README.md#connectivity-survives-supporting-suite-removal)).
- **Transport-provider contract:** Pluggable transport modules resolve endpoints
  and health checks cleanly (`verify`, `mesh-status`, `doctor`) without hardcoding
  raw IP addresses in skills or callers.
- **Sacred `sshd` & live-tunnel protection:** Updates and mesh refreshes never
  kill active `sshd` daemons or sever in-use SSH sessions (`docs/INVARIANTS.md`).

## Non-Goals / Boundaries

- **Not a remote session multiplexer:** Remote Copilot hosting belongs to
  [`agent-remote-driver`](../agent-remote-driver/README.md) and
  [`agent-bridge`](../agent-bridge/README.md) riding over `agent-ssh` aliases.
- **No upward dependency on `agent-worktrees`:** `agent-ssh` stays a lower-tier
  building block that accepts explicit paths or working directories.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Machine Fleet](../../machine-fleet/README.md#resumable-observation) · [SSH Bootstrap](../../machine-fleet/gateway/ssh-bootstrap/README.md)
