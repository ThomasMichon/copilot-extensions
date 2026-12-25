# Suite Invariants

These are the standing, cross-cutting **invariants** imposed upon every vision,
design pattern, and component implementation in `copilot-extensions`. When a
component is simplified or blindly re-derived from its north-star vision, these
invariants are the non-negotiable compatibility and safety boundaries the
resulting design must preserve.

Keep this document intentionally small and architectural: invariants guard real
interoperability, survivability, and user trust—never internal wire formats,
class names, or incidental implementation details.

---

## 1. Entrypoints, `PATH`, and Cross-Platform Shims

1. **Bootstrap & `<repo> update` Continuity:** The one-liner bootstrap entries
   (`install/new-footprint/bootstrap.{sh,ps1}` and
   `worktree-manager/bootstrap.{sh,ps1}`) and the `<repo> update` /
   `worktree-manager update` commands must always upgrade an existing machine
   cleanly without manual file surgery.
2. **`PATH`-First Execution:** Every public command (`agent-*`,
   `worktree-manager`, `fleet-manager`, and per-project `<repo>` binstubs) must
   work directly from `PATH` via standard `.sh`, `.cmd`, and `.ps1` shims.
   Neither human workflows nor agent skills may require per-session JSON command
   catalogs or hardcoded payload paths to invoke a tool.
3. **Cross-Platform & Architecture Parity:** Supported capabilities behave
   consistently across Windows 11 (`x64`/`ARM64`), Linux (`x64`/`ARM64`), and
   WSL2. On Windows, background and CLI-spawned subprocesses must never flash a
   console window (`CREATE_NO_WINDOW` / headless process launch).

## 2. Footprint, Startup, and Live-Session Survivability

4. **Promoted Footprints & "Start-Fresh-Then-Recover":** Under the
   `~/.copilot-extensions/` application footprint, only promoted footprints (with
   pre-built wheels; no `.whl`, `.pyz`, `.zip`, or `.exe` binaries committed to
   source) are valid install sources. Durable configuration and user data live
   outside immutable version slots. Incoming versions **start fresh immediately**
   without blocking on incumbent version checks, stale fences, or outgoing
   executables, reconstructing derived caches from durable anchors. Finite CLI
   invocations finish undisturbed on the slot they started on; only persistent
   long-running services perform cutover.
5. **Sacred / Mission-Critical Processes:** Live **`copilot`** CLI processes,
   **`session-host` (`agent-remote-driver`)** brokers, and **`sshd` / active SSH
   server and tunnel** listeners are sacred. No toolkit update, service restart,
   cutover, or garbage-collection sweep may terminate, drop, or orphan them.
6. **Break-Glass Anchor Autonomy:** A user must **always** be able to manually
   `cd` into any repository's anchor checkout and run `copilot` (using
   `CE_BREAKGLASS=1` or tripping the hook KillSwitch) to edit code, run tests,
   review, and perform an emergency merge—even when every `copilot-extensions`
   daemon, hook, or helper runtime is broken or stopped.
7. **Ultimate Fallback Connectivity (GCM & Static SSH):**
   - Git HTTPS operations must retain **Git Credential Manager (GCM)** as an
     ultimate fallback whenever `agent-vault` or credential relays are locked,
     stopped, or unreachable.
   - `agent-ssh` must materialize standard, self-sufficient `~/.ssh/config`
     profiles and exported keys on disk so passwordless `ssh <target>` continues
     working even if all `agent-*` runtimes are unavailable.
8. **KillSwitch Revertibility (Subsystem + GUID Table):** Hooks, autonomous
   dispatch roles, background updates, validation gates, helper daemons, and
   individual behavior-changing check-ins (via the master GUID table in
   `~/.copilot-extensions/killswitches.yaml` and `CE_KILLSWITCH`) must be
   revertible in `<1s` without rolling back an installation.

## 3. Operational Planes, Safety, and Decoupling

9. **Explicit `[DATA]` / `[PROC]` / `[TTY]` Separation & `--dry-run`:**
   - Interactive TUI surfaces (`worktree-manager` Picker, Companion, interactive
     mux attach) must hard-refuse when invoked without a real interactive
     terminal or when `COPILOT_AGENT_SESSION_ID` is set, preventing agents from
     hanging on background TUIs.
   - Consequential mutating CLI commands support `--dry-run` (`-n`) and
     idempotency keys (`--key` / natural slugs); unknown flags or subcommands
     fail fast with exit code `2` rather than falling through to session launch
     or positional IDs.
10. **Install vs. Adopt & UAC Consent:** Toolkit `install`/`update` mutates only
    machine-local toolkit state—never rewriting un-adopted repositories, never
    modifying non-toolkit OS settings (owned explicitly by reversible
    `agent-machines` packages), and never triggering UAC/elevation without
    single-purpose operator consent.
11. **À-la-Carte Decoupling & Single State Ownership:** Lower layers
    (`agent-ssh`, `agent-vault`, `agent-mcp`, `agent-worktrees`) operate
    standalone without higher layers (`agent-dispatch`, `fleet-manager`). Each
    durable state domain has a single authoritative owner.
12. **Public/Private Publication Safety:** Public commits, issues, PRs, docs,
    and tests remain persona-neutral and free of credentials, private hosts,
    machine names, internal accounts, and private tracker identifiers.

## See Also

- [Transitional compatibility & retirements](COMPATIBILITY.md)
- [Architecture overview](architecture.md)
- [Architecture patterns](patterns/README.md)
- [Visions index](../visions/README.md)
