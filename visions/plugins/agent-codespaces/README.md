# agent-codespaces — Vision

- **Subject:** The **GitHub Codespaces venue provider** of the agent fabric —
  provisioning Codespaces, driving sessions headlessly or interactively over a
  secured transport, and borrowing host credentials without persisting long-lived
  secrets inside the cloud environment.
- **Scope:** leaf (per-plugin vision under [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`docs/architecture.md`](../../../docs/architecture.md) ·
  [`plugins/agent-codespaces/README.md`](../../../plugins/agent-codespaces/README.md)

## Purpose & Intent

`agent-codespaces` lets an operator or coordinating agent burst work into a
GitHub Codespace under the same [`agent-bridge`](../agent-bridge/README.md) and
[`agent-worktrees`](../agent-worktrees/README.md) contract as a local worktree.
Sessions survive transient tunnel drops via [`agent-remote-driver`](../agent-remote-driver/README.md),
and host credentials are lent ephemeral-first over a local relay rather than
written to remote disk.

## Concepts & Components

- **`PATH`-first lifecycle & `[DATA]`/`[PROC]` planes:** `[DATA]` queries (`list`,
  `status`, `--format jsonl`) inspect Codespace health and leases; `[PROC]`
  verbs (`create`, `connect`, `stop`, `delete`) support `--dry-run`, idempotency
  keys (`--key`), and parent-claim tracking (`$CE_PARENT_CLAIM_REF`).
- **Ephemeral credential relay:** Git and API operations inside the Codespace
  authenticate through a host-bound relay with resilient reconnect, never
  storing static PATs in the container image or workspace.
- **Fabric venue parity:** Codespaces register as standard bridge/driver targets
  (`codespace:<name>`) so `agent-bridge`, `agent-dispatch`, and
  [Picker](../../picker/README.md) address them identically to SSH or container venues.

## Non-Goals / Boundaries

- **Not a general cloud VM provisioner:** Scoped strictly to GitHub Codespaces;
  arbitrary SSH hosts belong to [`agent-ssh`](../agent-ssh/README.md) and local
  OCI containers belong to [`agent-containers`](../agent-containers/README.md).
- **Never strand unclaimed Codespaces:** Outbound claims in `agent-worktrees`
  gate parent finalization until borrowed Codespaces are stopped or released.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Remote Interactive Sessions](../../remote-interactive-sessions/README.md) · [Picker](../../picker/README.md)
- Sibling venues & consumers: [agent-containers](../agent-containers/README.md) · [agent-ssh](../agent-ssh/README.md) · [agent-logger](../agent-logger/README.md)
