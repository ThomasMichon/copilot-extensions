# Transitional Compatibility and Retired Paradigms

Visions in `visions/` describe only the **target north star** (*pure should-be*).
During incremental migrations, keeping legacy shims alive for continuity must not
pollute vision documents into claiming that old and new architectures are both
permanent goals.

This ledger explicitly records:
1. **Active Transitional Bridges** — legacy surfaces temporarily maintained so
   in-flight agents and adopters keep working smoothly while replacements land.
2. **Retired Paradigms** — historical approaches intentionally superseded and
   closed to new feature or hardening work.

---

## 1. Active Transitional Bridges (Allowed Temporarily, Not North-Star)

| Area | Legacy Surface Allowed During Transition | Canonical North-Star Replacement | Retirement Gate |
|---|---|---|---|
| **Install Footprint** | Legacy `~/.agent-<name>/` per-plugin runtimes when `~/.copilot-extensions/install-footprint` is unset or `legacy`. | Unified `~/.copilot-extensions/` promoted-footprint slots managed by `worktree-manager` (`start-fresh-then-recover`). | Retired after fleet migration and default-flip of `install-footprint` to `new`. |
| **Command Invocation** | Existing payload-local `bin/` shims forwarding to the active runtime. | Direct `PATH`-first invocation (`~/.copilot-extensions/bin` / `~/.local/bin` + `<repo>` binstubs) paired with `MIGRATION_MAP` real-time CLI re-learning hints. | Payload-catalog `sessionStart` instruction files retire once skills flip to `PATH`-first; thin payload shims remain harmless pass-throughs. |
| **Pull Request CLI** | `agent-worktrees` PR verbs (`create-pr`, `pr-status`, `pr-watch`, `pr-merge`, `pr-complete`, `pr-ready`, `pr-*`) acting as thin forwarding aliases. | **`agent-pull-requests`** (`agent-pr` / `<repo> pr`) as the sole provider-neutral author, reviewer, and watch engine. | Retire duplicate `agent-worktrees` PR implementation once `agent-pull-requests` reaches full feature parity; keep thin CLI aliases for 1 release after skills migrate. |
| **Context Continuity** | `context-handoff` extension tools and `handoff-cli.mjs` entrypoints. | Native Copilot `new_context` + `session_artifacts` for same-session resets; **`agent-worktrees handoff`** for baton/artifact custody + **`agent-remote-driver` / `agent-bridge` / `agent-dispatch`** for inline session replacement. | Shrink `context-handoff` to thin wrappers over `agent-worktrees handoff` once absorbed. |
| **Sustained Agent Roles** | Static markdown role charters under `agent-roles`. | Reactive and scheduled role/task allocation driven natively by **`agent-dispatch`** via `agent-bridge`. | Fold role templates into `agent-dispatch` role definitions once simplified `agent-dispatch` loop qualification completes. |
| **CLI Verb Reorganization** | Flat top-level verb aliases mapped in each CLI's `MIGRATION_MAP` (emitting a 1-line `[CLI-UPDATED]` stderr note or structured Re-Learn Card). | Clean `noun verb` hierarchies separated into `[DATA]`, `[PROC]`, and `[TTY]` planes. | Remove silent execution aliases 1–2 releases after all in-repo skills and callers migrate; retain lightweight Re-Learn error hints. |

---

## 2. Explicitly Retired Paradigms (Do Not Extend or Re-Introduce)

New issues, efforts, PRs, and code-review requests must **not** expand or enforce
the following retired designs:

1. **Plugin Runtime Self-Installation / Hook Self-Provisioning:** Plugins are
   lightweight connectors and knowledge payloads; they do **not** create venvs
   or install runtimes during `sessionStart` hooks or first command use.
   Installation belongs to the bootstrapper and `<repo> update` /
   `worktree-manager`.
2. **Marketplace Installation Cells (`marketplace-scoped-installations`):**
   Multi-marketplace provenance hashing (`marketplaceId`, `installationId`,
   `sourceFingerprint` isolating every lock, command, and state root on one OS
   account) is retired. One user account hosts one active toolkit footprint
   (with `$COPILOT_EXTENSIONS_HOME` available for isolated clean-room testing).
3. **`live-sessions` as a Separate Concept:** `live-sessions` is fully
   deprecated. CLI (mux/TTY) and ACP/SDK sessions are equal citizens hosted on
   **`agent-remote-driver` (`copilot-driver-core`)** and discovered/driven
   uniformly by **`agent-bridge`** (with or without a managed worktree).
4. **`effort-agendas` Transactional Graph Database (`agenda_cli.py` v1/v2):**
   The 25-module `driving-effort-agendas` cursor store and `postToolUse` agenda
   adoption nudges are retired in favor of lean (`<=150-line`) Effort
   `README.md` checklists and native Copilot `session_artifacts`
   (`checkpoint.md`).
5. **Distributed Positive-Proof & Multi-File SHA-256 `preToolUse` Attestation:**
   Per-tool-call SHA-256 hashing of local Python scripts, CLI nonce flags
   (`--expected-*-nonce`), and stdin-blocking shell AST guards
   (`mention-guard.mjs`) are retired in favor of SQLite-WAL ACID transactions,
   caller idempotency keys (`--key`), fast path-boundary checks, and in-tool
   input sanitization inside `agent-pull-requests`.
6. **Standalone `process-telemetry` Spools & `process-registry` Broker:**
   Consolidated into the single 4-layer telemetry architecture (`visions/telemetry/README.md`).

## See Also

- [Suite invariants](INVARIANTS.md)
- [Architecture overview](architecture.md)
- [Umbrella simplification campaign](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/active/architecture-and-cli-simplification/README.md)
