# agent-containers — Vision

- **Subject:** The **local OCI container venue provider** of the agent fabric —
  provisioning isolated container workspaces and fleets (trusted dev and
  restricted sandbox postures) under the uniform `agent-bridge` coordination contract.
- **Scope:** leaf (per-plugin vision under [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`docs/architecture.md`](../../../docs/architecture.md) ·
  [`plugins/agent-containers/README.md`](../../../plugins/agent-containers/README.md)

## Purpose & Intent

`agent-containers` runs headless or interactive Copilot agents inside reproducible
Docker/Podman containers on local or fleet hosts—ideal for bounded test runs,
clean-room builds, background worker pools (`agent-dispatch`), and low-trust
sandboxes—while exposing them as standard `container:<id>` targets on `PATH`.

## Concepts & Components

- **Explicit security postures:** Distinguishes trusted development containers
  (scoped credential relay, mounted worktree) from restricted sandboxes (no
  ambient host secrets or network escalation), never conflating the two.
- **Lease-backed lifecycle (`[DATA]` & `[PROC]`):** `[DATA]` verbs (`list`,
  `status`, `--format jsonl`) inspect container leases; `[PROC]` verbs (`create`,
  `exec`, `stop`, `prune --dry-run`) bind outbound claims (`$CE_PARENT_CLAIM_REF`)
  so parent worktrees settle borrowed containers before finalization.
- **Warm worker pools:** Supports pre-built images and bounded warm pools for
  `agent-dispatch` without scaling host daemons per session.

## Non-Goals / Boundaries

- **Not a general production container orchestrator:** Application service
  deployment (e.g., Compose/Komodo stacks) stays outside `agent-containers`.
- **Never bake secrets into images:** Credentials enter only via ephemeral
  host-owned relays or runtime mounts.

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Remote Interactive Sessions](../../remote-interactive-sessions/README.md) · [agent-codespaces](../agent-codespaces/README.md)
