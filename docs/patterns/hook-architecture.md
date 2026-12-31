# Pattern: hook architecture (native shell, published files, fire-and-forget Python)

> **Serves the vision:** `visions/plugin-services` §`hooks-and-callbacks-are-transient`,
> §`process-count-scales-with-services-not-sessions`.
> **Building on:** [cold-spawn-latency-budget](cold-spawn-latency-budget.md)
> (what each process start costs),
> [session-scoped-dynamic-guidance](session-scoped-dynamic-guidance.md)
> (output-free guidance delivery),
> [uniform-runtime-resolution](uniform-runtime-resolution.md) (stable binstubs
> and version slots), and
> [windows-background-process-launch](windows-background-process-launch.md)
> (how a detached start stays invisible).
> **Enforced by:** `tools/check-hook-architecture.py` (CI, "Hook architecture").

This is the binding constraint document for every hook that a
copilot-extensions plugin declares in `plugins/<plugin>/hooks.json`
(`sessionStart`, `preToolUse`, `postToolUse`, `sessionEnd` and any later
event). Read it before you add or change a hook.

## Rules

1. **A hook does its primary logic in its native shell.** The `bash` entry
   runs POSIX `sh`/`bash`; the `powershell` entry runs Windows PowerShell 5.1
   syntax (no PowerShell 7-only features); a `.cmd` entry runs `cmd`. A hook
   must not start Python: no `python`, `python3`, `py`, `uv run`, `uvx`,
   `hook-uv-python` or bootstrap-Python helper, no inline Python heredoc, and
   no `.py` program, except a listed `exec-client` transport as defined below.
2. **The plugin hook redirects quickly.** The plugin payload hook entry is
   thin. It locates the **installed stable hook binstub** for its plugin
   (installer-owned, under the plugin's install root, for example
   `~/.agent-worktrees/bin/pre-tool-hook.ps1`), and runs it. The binstub
   redirects to the selected **version slot** through the existing installer
   machinery (`runtime_install`, the `current` marker and `last-known-good`;
   see [uniform-runtime-resolution](uniform-runtime-resolution.md)). Do not
   add a second binstub or slot mechanism. When the binstub is not installed
   yet, the payload hook degrades (rule 5); it does not run the payload copy
   of a Python program instead.
3. **The hook reads published values; it does not compute them.** Anything
   that needs Python, network, `git` history walks, JSON-heavy processing or
   more than a few file reads is computed ahead of time by the owning service
   (daemon, installer or CLI) and written to a published file. The hook reads
   that file. See [Published-file contract](#published-file-contract).
4. **Python from a hook is fire-and-forget only.** The one permitted reason
   for a hook to cause Python to run is to start or restart a stopped
   daemon. The hook starts it detached (no inherited stdout/stderr, no wait
   on its exit or output, hidden window on Windows), through the installed
   binstub, and returns at once. The hook never blocks on Python, never reads
   its output, and never retries in a loop. The started daemon takes its
   single-instance lease as usual, so a duplicate start exits at once; the
   hook never supervises it and never becomes the daemon itself. The only
   exceptions to this rule are listed `binstub-runtime` and `exec-client` entries (see
   [Allowed exceptions](#allowed-exceptions)).
5. **Missing or stale data degrades fast.** If the binstub, the published
   file or the daemon is not ready, the hook emits nothing (or `{}` where a
   JSON object is required), or the last known published value with its
   staleness stated. It does not compute a replacement, install anything or
   wait. One short stderr line may name the gap.
6. **Keep startup output and behavior stable.** A conversion to native shell
   keeps the same stdout contract, exit code and written files as the program
   it replaces. Prove it with the plugin's existing hook tests plus tests for
   the native entry on both Windows PowerShell 5.1 and `sh`.
7. **Keep `sessionStart` free of install checks, rote drop-ins, and static
   writers.**
   - Do not add `bootstrap-check`, version-check, or installer-launching logic
     to `sessionStart`. Explicit setup, updates, and package installers own
     runtime installation and upgrades.
   - Do not add per-session `register-*` drop-in hooks for static plugin
     manifests. Consuming services discover static manifests on demand through
     registered repositories and active plugin roots with TTL/mtime caching.
   - Deliver static policy prose and static command-catalog pointers as
     always-applied plugin rules (`rules/<topic>.mdc`). Reserve dynamic `sessionStart`
     writers for genuine per-session computed facts with bounded output and
     caching.
8. **Keep `preToolUse` and `postToolUse` hot paths narrow and bounded.** Every
   tool hook declares a tight `matcher` covering only the tool names it handles
   (kept equal to the handler's tool sets by a test) so unmatched tool calls
   start no shell. Never run network requests, `git` history walks, or uncached
   directory scans inside a tool hook; read published files or make one
   strictly bounded local IPC call to an existing warm resident (or, where
   listed in [Allowed exceptions](#allowed-exceptions), one bounded
   `binstub-runtime` call for a policy decision that cannot be precomputed),
   and degrade fast when the backend is busy or absent.
9. **SDK extensions (`extension.mjs`) follow the same readiness and callback
   discipline.** Extensions load concurrently at session start under a shared
   readiness window. Reach `joinSession` / `ready` immediately: defer
   background initialization, scheduler probes, subprocess launches, and
   filesystem walks until *after* the readiness handshake succeeds. Keep
   extension-registered `sessionStart`, `preToolUse`, `postToolUse`, and
   `sessionEnd` callbacks non-blocking, strictly time-bounded, isolated against
   non-critical errors, and cleanly torn down on shutdown or opt-out.
10. **Keep shared-data critical sections short; never starve hooks on
    background locks.** Shared-state, record, and SQLite locks guard brief
    metadata transitions only—never subprocesses, `git` commands, network I/O,
    or directory scans. Background monitors and reconcilers snapshot under a
    short lock, compute lock-free, and publish atomically so synchronous
    `preToolUse`/`postToolUse` hooks do not stall or degrade into
    `state-lock-busy` policy blindness. Dedicated singleton, cutover, and
    installation ownership leases remain separate from hot-path state locks.

## Time budget

`timeoutSec` in `hooks.json` (10-45 s today) is a safety cap for a stuck
host, not a budget. The host also enforces a hard **1.5 s shutdown budget** on
deferred `sessionEnd` hooks—any `sessionEnd` hook that spawns cold PowerShell
plus heavy Python imports (~1.8–2.3 s) gets aborted by Copilot CLI before
completing deregistration. The design budget is:

| Hook kind | Budget for the hook's own work (after its shell started) |
|---|---|
| `preToolUse` / `postToolUse` (runs on every matched tool call) | 50 ms typical, 100 ms worst case |
| `sessionStart` | 100 ms typical, 250 ms worst case (for single-hook consolidated `agent-worktrees` pass, warm pass stays well under the remaining hook deadline) |
| `sessionEnd` (must complete inside the host's 1.5 s shutdown budget including shell startup) | <= 250 ms typical, <= 500 ms worst case; prefer warm IPC or atomic file mark over cold Python imports |
| Fire-and-forget daemon start | the detached spawn call only (under 30 ms); never the daemon's start-up |

The shell start itself (about 210 ms for `powershell.exe` on Windows, see
[cold-spawn-latency-budget](cold-spawn-latency-budget.md)) is paid once per
declared hook entry, so merge sibling entries instead of adding new ones.
A tool hook whose work applies only to some tools declares a `matcher` (a
regular expression the whole tool name must match) so every other tool call
starts no shell at all, and a test keeps that matcher equal to the tool sets
its code acts on. `agent-worktrees` and `copilot-extensions-maintainer` show
the shape. A plugin with an SDK extension can also serve matched calls in
the extension process. A hook file cannot skip an entry conditionally, so the
matched command entry still starts its shell. With valid resident proof it
can exit before evaluating command policy, but native ingress work may still
run. The Worktrees PowerShell pre-tool shell entry loads its native script
to leave the payload directory before reading stdin and checking that proof.
On Windows its resident pre-tool path also asks the running monitor to evaluate
the guards rather than starting an interpreter per call. It falls back to the
local policy on any doubt, including a monitor whose loaded guard sources differ
from the caller's.
Measure changes with [performance-measurement](performance-measurement.md).

The Worktrees `powershell|pwsh` tool entries use `exec` to start `cmd` and
one stdlib-only Python client with `-S`, without starting PowerShell. The
remaining cross-platform tool names retain the native shell entries, with
disjoint matchers: `cmd.exe` must never be selected for `bash` or write tools
on Unix. There is no resident environment enrollment in this transport
change. The client keeps managed-session admission, resident handover proof,
bounded IPC and its existing policy fallback.

Outside `COPILOT_EXTENSIONS_CONTEXT`, the `tool-hook.cmd` launcher prefers the
installed `agent-worktrees` `current-version` slot interpreter (honoring
`install-footprint`) before falling back to ambient `PATH` `python.exe` /
`python3.exe` / `py.exe`, so hosts where Python < 3.10 precedes Python 3.10+ on
system `PATH` do not fall back into PowerShell on every tool call. The launcher
excludes WindowsApps interpreter aliases. When no interpreter
or client is available it selects the existing PowerShell implementation
before reading stdin. An interpreter older than Python 3.10 delegates to that
same implementation before importing the client dependencies or reading stdin,
forwarding all three standard streams. Once evaluation starts, an unsuccessful
exit is reported without replaying input or appending replacement JSON: delivery and effects
may already have occurred. The launcher exits zero on an unavailable path;
an exec failure is not an implicit policy denial.

The stdlib registry reader accepts JSON registry documents as well as the
existing YAML subset. Post-tool fallback never reads or updates legacy tracking
when an installation context is selected; an unavailable selected resident
reports unconfirmed completion instead.

## Redirect chain

```text
plugins/<plugin>/hooks.json entry (inline bash / powershell, thin)
  -> installed stable hook binstub   (~/.<plugin>/bin/<hook>.{sh,ps1,cmd}, native shell)
      -> version-slot implementation (~/.<plugin>/versions/<v>/..., native shell)
          -> reads published files   (~/.<plugin>/published/<topic>.*)
          -> optional: detached daemon start through the installed CLI binstub
```

The installed binstub is the stable path that survives plugin updates. The
version slot holds the code of the selected release. The plugin payload copy
is used only when the plugin has no installed runtime (payload-only plugins);
then the payload script is the native implementation.

## Published-file contract

A service that publishes a value for hooks follows these rules:

- **Location.** Under the plugin's own install/state root, in a `published/`
  directory: `~/.<plugin>/published/<topic>.<ext>` (Windows:
  `%USERPROFILE%\.<plugin>\published\`). Per-session values use the session
  state folder that the hook already receives
  (`~/.copilot/session-state/<sessionId>/...`). Never write published files
  into a source checkout.
- **Shape.** Line-oriented and shell-readable without a JSON parser: either
  the final ready-to-emit text (for example a guidance Markdown body or a
  complete hook JSON response), or `key=value` lines. The first line is
  `schema=<n>`; a reader that does not know the schema degrades (rule 5).
- **Freshness.** The file's modification time is the freshness signal. Each
  topic documents its maximum age (for example 24 h for install facts,
  5 min for live status). A reader treats an older file as stale: it uses
  the value only where the topic says that a stale value is safe, and states
  that it is stale.
- **Atomic write.** Write to a temporary file in the same directory, flush,
  then rename over the target (`os.replace` in Python). Readers never see a
  partial file. A writer that fails leaves the previous file in place.
- **Ownership.** One owning service writes each topic. Hooks only read. The
  owner refreshes the file when its inputs change (install, update, config
  change) and on its own schedule, not on hook demand.

## Allowed exceptions

The validator keeps an explicit allowlist in
`tools/hook-architecture-allowlist.json`. Each entry names one hook file (or
inline `hooks.json` entry), the reason and its status:

- `pending-conversion` — an existing hook that still starts Python and is
  scheduled for conversion. The list only shrinks: the validator fails when a
  listed file no longer starts Python (remove the entry), and when a new hook
  starts Python without an entry.
- `binstub-runtime` — a hook that must reach the Python runtime because the
  work cannot be precomputed (for example a policy decision that depends on
  the exact tool input). This status is the one explicit override of rule 4:
  the hook may wait for the result of one call. It is bounded as follows:
  - The hook calls the installed CLI binstub once, synchronously, with a hard
    timeout that the hook itself enforces (2 s for `preToolUse` /
    `postToolUse`, 5 s for `sessionStart`, and <= 1.0 s for `sessionEnd` so
    shell startup, call execution, and cleanup all complete inside the host's
    1.5 s total shutdown ceiling). The time budget above does not apply to that
    one call for `preToolUse`, `postToolUse`, or `sessionStart`, but a
    `sessionEnd` entry—exception or not—must still finish within the host's
    1.5 s total shutdown deadline.
  - The binstub returns the decision as the complete hook JSON response on
    stdout. The hook passes it through unchanged and does not parse it.
  - On a missing binstub, a not-ready runtime, a timeout, a non-zero exit or
    empty output, the hook fails soft: it emits the hook's documented
    no-decision response (`{}` for a policy hook) and exits 0. It never
    retries, installs or computes the decision itself.
  - The reason in the allowlist explains why a published file cannot serve
    the decision.
- `exec-client` — a measured tool-hook transport replacing an expensive
  shell start with a single already-installed interpreter. It must use only
  the standard library, skip site initialization, retain the canonical
  admission/decision/fallback path and its existing deadlines, never install
  a runtime, and never retry an uncertain delivery. Platform-specific exec
  entries must not select cross-platform tools. Native execution tests cover
  exact stdin/stdout, absent runtime, nonzero child, and disjoint matchers.
  Measure the complete matched pre/post chain, including process starts;
  faster interpreter-only numbers do not satisfy the latency acceptance gate.

Reading an installed venv's or slot's interpreter path to check that a
runtime is provisioned (`Test-Path ...\Scripts\python.exe`) is a file check,
not a Python start, and is allowed.

## What the validator checks

`tools/check-hook-architecture.py` reads every `plugins/*/hooks.json`, each
inline shell command, `exec` plus `args`, platform override, and each plugin script that an entry
names directly (resolved against the plugin root, so `hooks/start.sh`,
`scripts/nested/start.sh` and `$r/scripts/start.sh` are all found). In code,
after whole-line and trailing comments are removed (a `#` inside quotes is
kept), it reports a Python start when it finds
a `python`/`python3`/`py` command lookup, or an interpreter in command
position (line start, after `;`, `|`, `&`, `(`, `{`, `!`, CMD's `@`, or a
keyword such as `if`, `while`, `then` or `call`), named directly or by a
qualified path such as `/usr/bin/python3` or `C:\...\python.exe`, a call through an
interpreter variable (`& $python`, `-FilePath $py`, `"$py" hook.py`, ` hook.py`), `uv run` or
`uvx`, a Python selector helper (`hook-uv-python`, `bootstrap-python`,
`*_python` shell functions), or an inline Python heredoc. A `.py` file name
alone (for example in a hash or freshness list) is not a Python start. It does not follow helpers that those scripts call;
reviewers check the rest of the chain against this document.

Run it locally with `tools/run-python tools/check-hook-architecture.py`.
