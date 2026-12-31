# Plugin Service Model — Vision

- **Subject:** The copilot-extensions **service and connector model** — how
  independently installed applications expose and coordinate local services, and
  how lightweight Copilot plugins reach them over `PATH` and bounded local IPC.
- **Scope:** branch (links cross-cutting and per-plugin child visions)
- **Status:** Active
- **Last revised:** 2026-12-17
- **Reality docs:** [`docs/architecture.md`](../../docs/architecture.md) ·
  [`docs/install-contract.md`](../../docs/install-contract.md) ·
  [`docs/INVARIANTS.md`](../../docs/INVARIANTS.md) ·
  [`docs/COMPATIBILITY.md`](../../docs/COMPATIBILITY.md)

## Purpose & Intent

Copilot plugins deliver skills, rules, agents, and thin connectors; runtime
applications and services have independent installation and lifecycle owners.
Enabling a plugin never constructs virtual environments or mutates host state
behind a session hook. Independent components stand on their own (*à-la-carte
independence*), compose cleanly when installed together, and keep machine daemon
counts proportional to active services rather than open Copilot sessions.

## Concepts & Components

### Connector-only plugin payloads

Plugins are strictly prose and thin-script carriers for Copilot: skills,
rules, agents, hooks, and minimal `PATH`-first connectors. Tool, CLI, daemon,
and container service implementation source lives in dedicated first-class
source homes (`libs/`, `apps/<domain>/`, and `services/<domain>/`) with
consistent domain naming between user-space apps and containerized fleet
services. Command execution resolves the active promoted runtime slot without
per-session command-catalog files or nested bootstrap scripts. When a required
runtime is absent, the connector fails fast with a single setup/update
instruction rather than installing inline.

### Setup-owned Python prerequisite

Interpreter and package provisioning belong exclusively to explicit setup and
update flows (`worktree-manager` and standalone `install.*` entrypoints), using
`uv`-managed Python environments outside plugin payload directories.

### Self-provisioning runtime

Standalone application installers (`install.sh` / `install.ps1`) and the
out-of-plugin bootstrapper own full self-contained provisioning of their runtime
slots. Hook and first-use command paths never self-provision (`docs/COMPATIBILITY.md`).

### One authority per lifecycle decision

Each runtime footprint, daemon lease, and state store has one lifecycle owner.
Connectors discover and call running services; they do not race to replace,
restart, or garbage-collect a sibling application's runtime.

### Identity resolves by name, not path

Components address repositories, machines, venues, and services by logical name,
resolving concrete filesystem paths or endpoints through the authoritative owner
at the moment of use rather than caching machine-specific paths in durable state.

### Process count scales with services, not sessions

Ten concurrent Copilot sessions share the same bounded set of user-level service
daemons (or direct SQLite-WAL state stores) as one session. Hooks and CLI calls
are transient clients that bound their timeouts and never leave orphan workers.

### User-owned coordination boundary

All local IPC endpoints, SQLite-WAL stores, and state directories live inside the
OS user's permission boundary (`~/.copilot-extensions/`), authenticating local
peers via OS filesystem permissions or loopback tokens without multi-cell
provenance hashing on a single user account.

### Zero-downtime cutover

Updates prepare a new immutable runtime slot alongside the active one, verify
health, atomically flip `current` and `PATH` binstubs, and retain the previous
slot until every finite PID using it exits (`docs/INVARIANTS.md`).

### Version-skew-tolerant contracts

CLI JSON outputs, SQLite schemas, and service APIs evolve additively with explicit
schema versions, ignoring unknown fields so older live sessions keep working
after a background runtime update.

### Interoperate across version skew

When CLI verbs move or consolidate, commands consult a lightweight `MIGRATION_MAP`
to guide or forward legacy invocations in real time so mid-session agents re-learn
the updated palette without losing tools mid-turn.

### Progress-aware service and tool operations

Long-running operations stream structured progress on stderr or NDJSON (`--format jsonl`)
and honor bounded timeouts, `[DATA]`/`[PROC]`/`[TTY]` plane separation, and
Two-Tier KillSwitches (`~/.copilot-extensions/killswitches.yaml`).

## Non-Goals / Boundaries

- **No tool or service source inside `plugins/`:** `plugins/` contains only
  Copilot prose (`skills/`, `agents/`, `rules/`), manifests, hooks, and thin
  frontdoor scripts; runtime implementation packages belong in `libs/`,
  `apps/<domain>/`, and `services/<domain>/`.
- **No hook or first-use venv builds:** Plugins never run `pip`/`uv sync` during
  `sessionStart`, `preToolUse`, or ordinary CLI reads.
- **No per-marketplace installation cells:** One OS user account hosts one active
  toolkit footprint (overridable via `$COPILOT_EXTENSIONS_HOME` for clean-room tests).
- **No mandatory central broker for standalone tools:** Read-mostly state uses
  SQLite-WAL directly; daemons exist only where background watching or network
  multiplexing requires a resident process.

## See Also

- [Visions index](../README.md) · [Suite invariants](../../docs/INVARIANTS.md) · [Compatibility ledger](../../docs/COMPATIBILITY.md)
- Child visions: [Runtime assembly](runtime-assembly/README.md) · [Disposable runtimes](disposable-runtimes/README.md)
- Related visions: [Installer & Configurator](../installer/README.md) · [Agent Fabric](../agent-fabric/README.md) · [Machine Fleet](../machine-fleet/README.md) · [Vault](../vault/README.md) · [Copilot Driver](../plugins/agent-remote-driver/README.md)
