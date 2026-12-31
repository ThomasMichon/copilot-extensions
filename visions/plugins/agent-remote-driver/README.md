# Copilot Driver (`agent-remote-driver`) — Vision

- **Subject:** **`agent-remote-driver` (`copilot-driver-core`)** — the unified
  Session Host, terminal multiplexer wrapper, and ACP-compatible broker hosting
  both headed CLI and headless SDK/ACP Copilot sessions.
- **Scope:** leaf (session-hosting foundation within [agent-fabric](../../agent-fabric/README.md))
- **Status:** Active
- **Last revised:** 2026-12-29
- **Reality docs:** [`plugins/agent-remote-driver/README.md`](../../../plugins/agent-remote-driver/README.md) ·
  [`plugins/agent-bridge/docs/architecture.md`](../../../plugins/agent-bridge/docs/architecture.md) ·
  [`docs/INVARIANTS.md`](../../../docs/INVARIANTS.md)

## Purpose & Intent

Every Driver-managed Copilot session—whether launched interactively in a human's
terminal multiplexer (`tmux` / `psmux`) or spawned headlessly over ACP—runs under
one small, durable **Session Host** (`agent-remote-driver`), while preserving
toolkit-independent standalone `copilot` break-glass operation (`docs/INVARIANTS.md` § 6)
and alternative session hosts (`visions/session-hosting/README.md`). Within Driver,
headed CLI and headless ACP sessions are equal first-class citizens, retiring the
separate `live-sessions` architecture (`docs/COMPATIBILITY.md`).

## Concepts & Components

- **Sacred `session-host` lifetime:** Each running `session-host` and its child
  `copilot` process form a Sacred Process pair (`docs/INVARIANTS.md`): toolkit
  upgrades, [`agent-bridge`](../agent-bridge/README.md) restarts, and
  [authoritative runtime replacement](../../installer/README.md#authoritative-runtime-replacement)
  never terminate an active session mid-turn.
- **Headed ↔ headless parity:** Multiplexer-backed interactive sessions expose
  the same health, turn-state, peek, and prompt-injection contract as headless
  ACP sessions ([cli-default-bridging](../../cli-default-bridging/README.md),
  [remote-interactive-sessions](../../remote-interactive-sessions/README.md)).
- **Minimal standalone footprint:** Ships with minimal dependencies so SSH hosts,
  containers, and Codespaces can host durable sessions without installing the
  full control-plane UI ([runtime-assembly](../../plugin-services/runtime-assembly/README.md)).
- **Fast cached headed startup & sanitized refusal:** Headed execution reuses a
  content-addressed Session Host runtime bundle cached outside removable
  installation slots and verified against its trusted digest and interpreter
  identity, avoiding per-launch bundle rebuilds and redundant support probes.
  Pre-admitted launches bind their attempt, exact session, workspace, and
  command through an explicit one-shot handoff without a blocking multi-process
  admit callback loop or inherited environment state; legacy startup admission
  callbacks surface bounded, allowlisted refusal reasons without leaking local
  identifiers.

## Non-Goals / Boundaries

- **No repository or task policy:** Workspace identity belongs to
  [`agent-worktrees`](../agent-worktrees/README.md) and cross-venue routing
  belongs to [`agent-bridge`](../agent-bridge/README.md).

## See Also

- [Agent Fabric](../../agent-fabric/README.md) · [Session Hosting](../../session-hosting/README.md) · [Installer & Configurator](../../installer/README.md)
- Related visions: [agent-bridge](../agent-bridge/README.md) · [agent-worktrees](../agent-worktrees/README.md) · [CLI Default Bridging](../../cli-default-bridging/README.md)
