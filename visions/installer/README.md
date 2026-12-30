# Installer & Configurator — Vision

- **Subject:** **Worktree Manager** — the standalone, out-of-plugin bootstrapper,
  configurator, updater, and optional interactive TUI control plane for the
  `copilot-extensions` toolkit under `~/.copilot-extensions/`.
- **Scope:** branch (application intent; configuration and footprint children below)
- **Status:** Active
- **Last revised:** 2026-12-30
- **Reality docs:** [`docs/install-contract.md`](../../docs/install-contract.md) ·
  [`docs/architecture.md`](../../docs/architecture.md) ·
  [`docs/INVARIANTS.md`](../../docs/INVARIANTS.md)

## Purpose & Intent

A user should take a bare machine to a working `copilot-extensions` harness from
one obvious out-of-plugin command, then rely on that same application (`worktree-manager`)
to configure, doctor, update, and optionally browse worktrees and agent sessions.
Because plugins are inert connectors, the bootstrapper lives outside the plugin
pipe and prepares `~/.copilot-extensions/` (`bin/`, immutable `slots/<version>/`,
and `start-fresh-then-recover` runtime state) before any agent session needs it.

## Concepts & Components

### Out-of-plugin delivery

`worktree-manager` is fetched and installed directly as a standalone application,
never bootstrapped inside a Copilot plugin hook. Plugins never depend on Manager
at runtime, and each standalone service retains its own direct `install.*` path.

### Repository-selected suite source and blessed-version pins

Onboarding reconciles registered harness repositories and machine roles from
durable user configuration, pairing private knowledge repositories when declared
without granting implicit repository credentials. A consuming harness repository
declares a pinned, verified ("blessed") suite release in its committed
configuration so ordinary consumers install and update to a known-good version
by default rather than floating on development branches. Machines explicitly
enrolled in canary or fleet tracks may override that pin with a promoted local
footprint without changing the default consumer experience.

### Finite installation controller

Every install, update, or repair run executes as a finite controller with bounded
locks and clear terminal exit codes, never leaving an immortal updater daemon.

### Authoritative runtime replacement

Matching the incumbent implementation may let an update reuse a compatible
construction path. A mismatch selects a different path using an independently
verified incoming implementation. It does not block replacement by itself.
Invalid source or artifact provenance still blocks construction and activation.

Updates stage a complete candidate slot under `~/.copilot-extensions/slots/<ver>/`,
verify imports and entrypoints, atomically switch the `current` pointer and
`~/.copilot-extensions/bin` (`PATH`) shims, and keep prior slots intact while any
finite process still holds them (`docs/INVARIANTS.md`).

### Foreground update and independent service startup

Foreground CLI updates remain cancellable by the caller while spawning or
handing off resident services in their own independent OS process group/scope so
caller exit never kills a newly started daemon.

### Apps start and recover before they hand off

Updated services adopt or reconstruct durable state (`start-fresh-then-recover`
from Git, Copilot session state, and SQLite-WAL stores) and pass readiness checks
before retiring the predecessor generation—falling back to bounded, identity-scoped
cold replacement when warm handoff is unavailable, incompatible, unsettled, or
blocked by an exclusive lock (`docs/install-contract.md`), while never disturbing
session hosts or connectivity.

### uv-managed Python

All Python runtimes use pinned, reproducible `uv`-managed interpreters and wheels
under `~/.copilot-extensions/`, isolated from system Python.

### Consented background maintenance

Automatic updates (`--auto`) are strictly opt-in, obey `killswitches.yaml`
(`updates.auto` / `updates.bootstrap`), and announce intentional host maintenance
via `~/.copilot-extensions/maintenance.json` without killing Sacred Processes
(`copilot`, `session-host`, `sshd`). Fleet and canary hosts that opt into
continuous dogfooding run scheduled automatic updates on a 2–4 hour interval
against a locally promoted `dev` footprint (using atomic snapshot swaps,
transactional rollback backups, and scheduled backup/slot pruning), while
default harness consumers stay on the repository's pinned blessed release until
an explicit advance or blessed-pin update.

### On-demand historical cleanup

Retiring drained runtime slots and superseded legacy `~/.agent-*` footprints is
an explicit, dry-runnable maintenance action (`footprint` / `cleanup`), never a
blind recursive delete of unattributed user files. Bounded, fail-closed
reclamation of strictly disposable runtime/installer debris (abandoned
staging/deletion residue, superseded source-preparation caches, orphaned retired
payload snapshots, moved-aside legacy venvs, unreferenced legacy runtime cells
and retired non-rollback slots, and unreferenced vendored tool copies) may run
automatically during normal retention and update cycles, provided active,
leased, launcher-referenced, and rollback-required generations and all durable
user state remain untouched.

### Legacy force-fresh installation

When durable runtime caches or derived indexes corrupt, operators can force a
fresh slot + state reconstruction without losing Git checkouts, vault files, or
authoritative configuration.

## Non-Goals / Boundaries

- **Never block headless agents on interactive TUIs:** Bare Picker launches belong
  strictly to `[TTY]` human terminals and refuse to block whenever
  `COPILOT_AGENT_SESSION_ID` is set or no real interactive TTY is attached
  (`docs/INVARIANTS.md` § 9).
- **Never sever Sacred Connectivity:** Installer/update flows never terminate
  live `copilot`, `session-host`, or `sshd` processes, and never overwrite static
  `~/.ssh/config` or Git Credential Manager fallbacks (`docs/INVARIANTS.md`).

## See Also

- [Plugin Service Model](../plugin-services/README.md) · [Suite invariants](../../docs/INVARIANTS.md) · [Compatibility ledger](../../docs/COMPATIBILITY.md)
- Child visions: [Configurator](configurator/README.md) · [Application footprints](application-footprints/README.md) · [Supplementary installables](supplementary-installables/README.md)
- Related visions: [Picker](../picker/README.md) · [Agent Fabric](../agent-fabric/README.md) · [Session Hosting](../session-hosting/README.md) · [Machine state and maintenance](../plugins/agent-machines/README.md)
