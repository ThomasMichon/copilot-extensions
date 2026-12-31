---
name: agent-bridge-troubleshooting
description: 'Diagnose agent-bridge transport, ACP resume, 409/disconnect, relay-auth, or CodeSpace dispatch failures read-only without destroying evidence or shared state.'
---

# Troubleshooting agent-bridge transport and dispatch

Invoke `agent-bridge` directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder available as a compatibility forwarder when `PATH` was not inherited).

For `carrier_unavailable`, EOF, a timeout, or an apparently unavailable Bridge,
first read [transport failure classification](../../docs/transport-diagnostics.md).
Distinguish local service health, SSH progress, carrier negotiation, hosting
Bridge response and operation acceptance. A failed transport leaves unobserved
remote health **unknown**, not down; reconnectability does not authorize replay
of a mutation with an uncertain outcome. Preserve the session and do not restart
shared services to test an availability guess.

Diagnose a wedged dispatch without discarding the session, disturbing unrelated
work, or erasing the evidence. Two distinct
failure modes -- jump to the matching section:

- **ACP resume-hang** --
  `agent-bridge send codespace:<name>` (or any `resume`)
  against a **stopped multi-turn** session stalls in `[starting]` and never
  becomes usable. -> *Is this the resume-hang?* below.
- **Credential-relay flap** -- the dispatched agent authors + commits work fine,
  then **cannot fetch/push/PR**: git fails with `unable to get password` /
  `relay unreachable`. -> *Is this the credential-relay flap?* below.

If a **headed or interactive** Copilot CLI is stuck on `Loading...` or
`Resuming...`, invoke
`customizing-copilot:diagnosing-copilot-cli-startup` first. That skill owns mux
capture, interactive process/session logs, and startup-boundary classification;
return here when the differential reaches bridge-owned ACP recovery or
live-session registration.

Identify the mode and capture the trace. A resume-hang can stem from more than
one root cause -- do not assume it is a specific historical race without
evidence. One current known cause is a **Copilot enterprise management-policy
check that fails closed on permitting extension usage** (even for
already-approved extensions), where the policy API call **itself** then fails
on an auth timeout -- unstable auth produces failed extension loads and hangs.
Confirm via the process/session logs (see
`customizing-copilot:diagnosing-copilot-cli-startup`) rather than guessing.
The relay-flap fix (sticky port + buffered token-fetch + single-owner
republish) is tracked in **#580**.

> The examples use Windows PowerShell (the primary control-plane host). On a
> POSIX daemon host substitute the obvious equivalents: `ss -tlnp` / `lsof -i`
> for `Get-NetTCPConnection`, `ps -ef | grep agent_bridge` for the
> `Get-CimInstance` process query, and `$HOME` for `$env:USERPROFILE`.

## Authority boundary -- read-only first

Before an authorized stop or recovery, read
[stop and resume](../../docs/session-stop-and-resume.md).
An ended process remains a resumable conversation. Keep the worktree head, or
the last-known current session for an anchor or arbitrary working directory.
Conclude only during finalization or explicit successor handoff; do not clear
catalog entries to make a restart possible.

### Expected disconnect -- peek, then resume the same session

A one-off disconnect caused by a network disruption or by the daemon restarting
during a plugin update is normal transport recovery, not a wedged-session
signature. Preserve the session and continue in place:

```bash
agent-bridge peek <session>                  # when its current state is unclear
agent-bridge send <session> "<next prompt>"  # resumes the same persisted session
```

Do not `end` + `create`, start a replacement session, or restart the daemon.
`peek` reads the target's persisted state without launching Copilot, so it is the
safe way for a host agent to distinguish an interrupted client stream from a
still-running, idle, stopped-but-resumable, or genuinely unhealthy session.

### Cross-machine contact returns 503

Keep the exact conversation and configured `--host`. Check the error reason,
not just the status number:

- `bridge_inventory_incomplete`: the selected inventory could not establish
  the target. Check the project scope and the named host. Do not fall back to
  a profile send, which can start a different conversation.
- `owner_source_unavailable`: the hosting Bridge has not read the worktree
  data needed for this qualified address. Use the exact conversation ID and
  `--host` if you know them, or have the owner read its inventory.
- `carrier_unavailable` or `remote_bridge_unavailable`: follow the
  [transport failure procedure](../../docs/transport-diagnostics.md). Do not
  infer that the host or conversation is down.
- `unsupported_operation` / `unsupported_version` or `peer_mismatch` in
  `agent-bridge list --fleet --json` (`sources.hosts.<host>.peer_mismatch`):
  the remote peer answered, so it is not unreachable, but its Bridge or carrier
  build lacks a required operation/capability. Run
  `agent-bridge --json service status` on that host to inspect its
  `serving_identity` verdict passively without starting a stopped daemon.
- Accepted prompt, then unavailable result: the send already succeeded.
  Inspect the original receipt and conversation. Do not resend.

### Serving daemon differs from the installed selected build (`serving_identity`)

Run passive `agent-bridge --json service status` (or `agent-bridge status --json`,
which is also passive by default unless `--ensure` is passed) to compare the
live serving daemon against the installed selected slot without starting a
stopped daemon or triggering any restart or update:

- **`match`**: the live serving build equals the installed selected slot (valid
  for both unqualified catalog builds and exact selected `source_profile` builds).
- **`unknown`**: selection or version evidence is missing, non-local/forwarded,
  unusable, or incomparable (for example, a bare package version against a
  standalone `.profile.<hash>` slot). A `source_profile` label alone does not
  prove a mismatch or deployment state.
- **`mismatch`**: the live serving daemon differs from the installed selected
  slot, the routed active slot, or the CLI/protocol contract. Follow
  `serving_identity.return_path` (only when authorized):
  - Local cutover when the executing CLI matches the selected slot:
    `agent-bridge service restart` (zero-downtime cutover).
  - Reconciling an unverified CLI or mismatched installation:
    `worktree-manager update`.
  - Returning a host whose `[runtime_source]` policy was overridden from the
    default marketplace catalog: `worktree-manager runtime-source reset`
    followed by `worktree-manager update`.
  - Passive cutover responder (`slot.role == "passive"`): wait for cutover to
    finish and re-check against the active route rather than restarting.

### Unexpected resume/protocol behavior -- preserve and file

A resume that fails, remains contradictory, or repeatedly disconnects -- and
any unexpected timeout, status transition, or slow launch -- is **evidence**,
not permission to diagnose or repair the system. If the operator did not ask for
diagnosis, preserve the session, report/file the already-visible evidence, and
stop. When the operator does request diagnosis, stay read-only unless a mutating
step is separately authorized:

- inspect only (`status`, bounded `read --tail`, `peek`, persisted events/logs,
  routing/health, and exact process listings);
- preserve the existing bridge session and remote child;
- do **not** `stop`, `end`, recreate, or start a replacement session;
- do **not** restart/update/reinstall the bridge daemon, kill processes, stop/start a
  CodeSpace or provider, or edit `active.json`, `relay-port`, session databases,
  or other runtime state;
- report the evidence and file a bug in the owning tracker.

In particular, **never restart the shared bridge daemon just to clear a
session/protocol error**. Daemon-touching commands already self-heal a genuinely
down service, while a restart can disrupt unrelated sessions and hide the
original failure. The remediation sections below are reference procedures to
use only after explicit authorization; they are not the default next step.

## Is this the resume-hang? -- the signature

Investigate these symptoms without assuming a particular race or cause:

- `send`/`resume` of a **stopped, multi-turn** session goes `[starting]` and
  **does not reach `[idle]` within the normal client/startup window**. Any
  multi-minute resume/create delay is a failure signal to trace, not normal or
  "known" expected latency.
- The `send` fails immediately with **`HTTP 409: Session ... is starting, not idle`**.
- The **CodeSpace is healthy** -- a direct `agent-codespaces ssh <name>` works <!-- marketplace-isolation: allow provider-management -->
  throughout (the diagnostic SSH path skips plugin injection, which is *why* SSH
  succeeds while the `copilot --acp` launch hangs).
- Existing evidence may show that a **fresh `create`** on the same target
  reaches `[idle]` while resume hangs. Do not create a replacement merely to
  run this diagnostic control.
- **Check `events.jsonl` size before diagnosing a transport or auth race:** a
  multi-hundred-MiB or multi-GiB `~/.copilot/session-state/<acp_session_id>/events.jsonl`
  can cause multi-minute ACP `session/load` parse delays that look like a
  `[starting]` stall. Once the session is stopped/idle and operator-authorized,
  run `agent-logger`'s offline `session-sync chunk-events` (dry-run, then
  `--apply` with default verified ZIP backups; see `agent-logger:session-sync-setup`)
  to shrink the active head — note that this improves resume latency and
  memory, not total disk usage today.

If SSH itself fails, investigate the CodeSpace/transport boundary (see the
`agent-codespaces:codespaces-lifecycle` skill). An existing failed fresh-create
attempt is additional launch evidence, not a reason to create another session.

## Operator-authorized remediation -- preserve, stop, resume

Diagnose the retained session first. If process recovery is authorized, request
the ACP host's graceful stop/shutdown, verify its outcome, then resume the same
native conversation. Force-stop the exact Copilot process only after graceful
operations fail and within the applicable authority. Preserve the catalog,
transcript, pending messages and unknown effects; a stopped Bridge row does not
alone prove its retained process exited.

### Last resort -- explicit replacement

Only when the retained conversation cannot be recovered and the operator
explicitly authorizes dropping prior-turn context may a replacement be created.
Preserve the continuing objective and unresolved effects, reconcile the
worktree head and successor through the lifecycle owner, and capture any
required Bridge history before using the destructive `end` operation:

```bash
agent-bridge end <session>            # tears down the wedged session (bridge-side)
agent-bridge create <target> ...      # explicit replacement, not a recovery guarantee
```

This trades prior-turn context for a new start; it is not a harmless diagnostic.
`end` deletes the bridge-side session + its `events`, but the
target's own `~/.copilot/session-state/<acp_session_id>/events.jsonl` persists
independently on the CodeSpace (that's what `peek` reads -- see below).

## Decide BEFORE resuming -- payload-local `peek`

`agent-bridge peek <session|agent>` gives a **Copilot-free** reuse verdict +
context snapshot **without launching `copilot --acp`** (the thing that stalls).
It reads the target session's `events.jsonl` directly over SSH and distills
lifecycle/health, the recent message tail, a tool-call summary, and usage.

```bash
agent-bridge peek <session>            # human-readable snapshot + verdict
agent-bridge peek <session> --json     # machine-ingestible
```

A **`risky -- resumed without clean shutdown`** verdict records a
`session.resume` with no clean `session.shutdown`. It is evidence to diagnose,
not proof that the conversation is unrecoverable or permission to replace it.
Use `peek` to classify and report the session before supported recovery.

**What is it doing right now?** `agent-bridge presence <session|agent> [--json]`
reads the same transcript and answers `busy` (mid-turn), `awaiting_input` (an
unanswered permission request, or an ended turn in an interactive session),
`idle` (an ended turn in an autopilot or headless session), `absent` (shut down) or `unknown` (nothing
to go on, or a partial last line) -- never from self-reported activity. `peek
--json` carries the same `presence` block.

**What has it spent?** `agent-bridge usage <session|agent> [...] [--json]`
reads each transcript's newest usage report (Copilot's totals are cumulative across
resumes): premium requests and AIU, plus token counts once a session has shut down.
A figure the transcript doesn't carry is "not reported", never zero, and the total
names how many sessions reported (`coverage`). `peek --json` carries the same `usage`
block.

## The automatic recovery ladder (what the daemon does on its own)

`resume_session` self-heals the race -- do **not** intervene manually while its
recovery ladder is active:

1. **stop -> resume x3** (`_MAX_RESUME_ROUNDS`) with per-round timeouts. Each
   round re-rolls the Copilot launch race against the **same** ACP session, so
   prior-turn **context is preserved**. Recorded as `acp_resume_retry` events.
2. **end + create (last resort)** -- `resume_session(allow_recreate=True)`: after
   the ladder is exhausted, recreate a **fresh** ACP session **in place** (same
   bridge id, context dropped + context/handoff state reset). Recorded as
   `acp_resume_recreated` + `session_state_changed(recreated)`.

`submit_prompt` / `send` **opt in** to the last-resort recreate; an **explicit
`resume`** and handoff paths **do not** (so an explicit resume never silently
drops context). If even the ladder cannot recover, preserve the trace and file a
bug. Manual replacement is a last resort only under the separately authorized
procedure in [stop and resume](../../docs/session-stop-and-resume.md); never
routine `end` + `create`.

## Pull the persisted trace (diagnosing a fresh recurrence)

The `copilot --acp` child **stderr** (where "Resuming..." / extension messages
print) is **always captured**: INFO during the startup window, DEBUG after.
Look at:

- **`sessions.db` `events`** for the structured markers, newest first:
  - `acp_launch_timeout` -- a launch that stalled (`stderr_tail` included).
  - `acp_child_log` -- persisted child stderr lines.
  - `acp_resume_retry` -- a stop->resume ladder round fired.
  - `acp_resume_recreated` -- the end+create last resort fired.
- **The daemon log** -- the always-logged child stderr lives in
  **`~/.agent-bridge/agent-bridge-err.log`**. <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

> **Known gap:** for **CodeSpace** targets the child runs in the Session Host on
> the far side, so its stderr does not yet relay into the local `sessions.db`
> `acp_child_log`. For a CodeSpace, read the child stderr on the box, or use
> `peek` (which reads `events.jsonl` directly).

## Operator-authorized mitigations (attack the hang at the source)

> Extension-load hangs can have more than one cause. Confirm the actual
> failure signature (session logs, `diagnosing-copilot-cli-startup`) before
> picking a mitigation -- don't reach for a fix blind.

- **Stabilize auth first.** A known current cause is unstable
  authentication: the CLI's enterprise management-policy check for permitting
  extension usage fails closed (even for already-approved extensions) when
  its own policy API call times out, and that auth instability is what
  produces the failed extension loads / hang. Re-authenticating or waiting
  out a transient auth outage resolves this class before anything else does.
- **ACP `--no-experimental`** -- an operator-authorized diagnostic that disables
  extensions and sidesteps the extension-load leg of startup entirely (useful
  to confirm the hang is extension-load-related at all).

---

## Is this the credential-relay flap? -- the signature

The dispatched CodeSpace agent **does its work fine** (edits, builds, commits --
all local, auth-free), then **fails only when it needs the remote (ADO/GitHub)**:
`git fetch` / `pull` / `push` / PR creation. Tell-tales:

- Git errors: **`unable to get password`**, **`fatal: Authentication failed`**,
  or a credential-helper line like **`relay unreachable; served git credential
  from short-TTL cache`**.
- It fails **at push/PR time after a long turn** -- the auth-free work is done,
  so it looks like "everything's built but I can't ship it".
- **`agent-bridge service restart` fixes a *standalone* `agent-codespaces ssh` <!-- marketplace-isolation: allow service-provider-management -->
  connection but NOT the in-flight bridge session** -- the classic "contradiction".
  The standalone path is one stable SSH; the in-flight session's reverse-forward
  is the thing that's flapping. (So it is *not* merely the Windows
  no-ControlMaster / ephemeral-port issue.)

Root cause: the CodeSpace credential-relay **reverse-forward** (`-R
<listen>:127.0.0.1:<host_relay_port>`) keeps re-establishing because the **host
relay port is unstable** -- it oscillates (competing publishers / a cutover /
a stale published port), so every git credential fetch that lands in a
re-establish window hits a dead port. Fix tracked in **#580**.

## Operator-authorized remediation -- stop + resume the same session

**There is no non-destructive way to repair a *running* activation's relay
reverse-forward.** Don't burn time restarting the daemon or opening warm-up
connections to rescue it -- the wedged activation's `-R` cannot be
re-established under it.

By default, preserve the session, capture the trace below, and file a bug. When
the operator authorizes remediation, stop the activation and resume the **same**
session; do not delete it. Follow
[stop and resume](../../docs/session-stop-and-resume.md): retain the native
conversation ID, stop gracefully, verify the process exited, then resume
explicitly (`send` refuses a stopped conversation):

```bash
agent-bridge stop <session>              # preserves the conversation
agent-bridge --json resume <session> --legacy-selector --strict   # same session; refuses instead of replacing
agent-bridge send <session> "<low-context task>"   # only after the native ID is verified
```

Verify the native ID in the `resume` result matches the retained one before
sending; a mismatch or refusal is a recovery gap, not permission to create a
replacement. A CodeSpace conversation usually has no Worktrees workspace owner,
so plain `resume` (the exact workspace selector) refuses it; `--legacy-selector`
selects the original session contract and `--strict` keeps it from starting a
fresh conversation. Good low-context
validation prompts (they exercise the exact remote-auth path):
**"rebase on latest main"** or **"try pushing your work again"**. Tell the agent
to **STOP and report the exact error if git auth fails** rather than retry-loop.

> If the resumed session **still** flaps, the churn condition (a cutover
> mid-session, a stale published port) is still live -- go to *Diagnose the
> flap* and *Deeper checks* below. Do not replace the session to work around it.

**Last resort only.** `end` destructively deletes the retained Bridge session
and its events; it is not a process stop. Consider a replacement only when the
same session cannot be resumed after diagnosis, or for an explicit successor
handoff, and only with separate operator authorization after the work is
durably committed and its objective and unresolved effects are preserved.

## Diagnose the flap (persisted, non-destructive)

The reverse-forward activity is captured as `acp_child_log` events + the daemon
log. Count the flaps and read the port churn -- from the daemon log (simplest,
PowerShell):

```powershell
$_log = "$env:USERPROFILE\.agent-bridge\agent-bridge-err.log"  # marketplace-isolation: allow deployed-runtime-diagnostics
Select-String -Path $_log `
  -Pattern "reverse-forward|host relay port changed|relay unreachable"
```

...or from the persisted events, as a short Python script (avoids per-shell
quoting of the SQL; run with `python flaps.py`):

```python
import sqlite3, os
d = os.path.expanduser("~/.agent-bridge/sessions.db")  # marketplace-isolation: allow deployed-runtime-diagnostics
rows = sqlite3.connect(d).execute(
    "SELECT data_json FROM events WHERE event_type='acp_child_log'"
).fetchall()
flaps = [r for (r,) in rows if "port changed" in r]
print("flaps:", len(flaps))
for x in flaps[-8:]:
    print(x[:160])
```

A steady cadence of `host relay port changed (A -> B)` where the port never
settles -- **and the detected port differing from the one it just forwarded to** --
is the signature. A healthy session logs **one** `Credential relay
reverse-forward up ... (-R P:127.0.0.1:P)` and then stays quiet.

## Deeper checks -- split-brain / stale published port

The host relay port is published to **`~/.agent-bridge/relay-port`** and resolved <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
by `get_live_relay_port()`. Two ways it goes bad:

- **Stale/dead published port.** Compare the file against what's actually
  listening: if `relay-port` names a port **nothing listens on** while the live
  daemon's relay is on a *different* port, the publication is stale (a cutover
  that didn't republish). Sub-daemons resolve via this file, so they forward to
  a dead port.
  ```powershell
  Get-Content "$env:USERPROFILE\.agent-bridge\relay-port"          # published port # marketplace-isolation: allow deployed-runtime-diagnostics
  Get-NetTCPConnection -State Listen | ? { $_.LocalPort -eq <that port> }   # is anything there?
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" | ? CommandLine -match 'agent_bridge' | select ProcessId,ParentProcessId,CommandLine
  ```
- **Two relay publishers.** A zero-downtime deploy runs a **supervisor -> worker**
  pair (parent + child both `-m agent_bridge start`) -- that pair is **normal**.
  What's *not* normal is two daemons each **hosting + publishing** a relay (e.g.
  an un-retired generation), which flip-flops the file. `active.json` names the
  canonical serving pid/port; a relay-hosting python that is **not** that pid and
  is **not** its supervisor/worker is the stray. Record a genuinely stray daemon
  in the bug report. Stop an exact PID only as an operator-authorized
  diagnostic/remediation step -- never hand-hack `relay-port` /
  `current-version` / `active.json`.

> **Valid state, not a bug: on Windows the two `python.exe` show DIFFERENT
> interpreter paths.** The supervisor (parent) runs from the versioned-slot path
> `~/.agent-bridge/versions/<v>/Scripts/python.exe`; its worker **child** runs <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
> from the **base interpreter** `C:\Program Files\Python3XX\python.exe` -- and the
> *base-path child is the one bound to port 9280*. This interpreter-path
> difference is the **normal Windows stdlib-venv launcher redirect**, NOT version
> skew and NOT a stray/global install: a stdlib venv's `Scripts\python.exe` is a
> `venvlauncher.exe` that re-execs `home\python.exe` (from `pyvenv.cfg`) with the
> slot's `site-packages`. The child is still running the **versioned slot's**
> code (`sys.executable` = the slot path, `sys._base_executable` = the base). Do
> **not** kill the `Program Files\Python3XX\python.exe` worker thinking it's a
> rogue global daemon. Confirm it's one daemon: the base-path child's **PPID is
> the slot-path supervisor**, both share the **same start time**, and the slot's
> `pyvenv.cfg` shows `home = C:\Program Files\Python3XX`. (A bare
> `& "C:\Program Files\Python3XX\python.exe" -c "import agent_bridge"` fails on
> purpose -- run *directly* it bypasses the venv; the daemon child reaches the
> slot's packages only *through* the launcher.)

Until the durable fix (**#580**) lands, an operator may authorize **stop +
resume** of the same session after reviewing the evidence.

## Operator-authorized mitigations (relay flap)

- Prefer **stop + resume** of the same session over daemon restarts -- restarting
  the daemon under a live wedged session does not fix its `-R`.
- If auth is only briefly needed and the session is otherwise fine, a single
  targeted remote op over a fresh **standalone** `agent-codespaces ssh <name>` <!-- marketplace-isolation: allow provider-management -->
  connection re-warms/verifies auth on that one connection (it does **not** fix
  the in-flight bridge session's git -- that still needs stop + resume).

## Windows: daemon won't stay up / "auto-start not configured"

**Signature.** On Windows the daemon keeps ending up down (after a reboot, a
sleep, or a self-update), and/or the installer prints `auto-start ... is not
configured` or a scheduled-task `Access is denied.` warning. Often the daemon is
actually **up on a dynamic port** while `service status` looked wrong on the
legacy 9280 (fixed separately) -- always confirm via the routing table.

**What's fine / by design.**

- The scheduled task is **write-once bootstrap** and is *decoupled from the
  runtime version*: routine `update`s never rewrite it, and the daemon
  **self-heals on demand** -- any daemon-touching command (`send`/`wait`/`read`/
  `agents`/`sessions`) boots a down daemon (persistence-correct detached spawn).
  So a missing/broken auto-start task is a convenience gap, not an outage: the
  next command brings the bridge back. Confirm live state, don't assume "down":

  ```pwsh
  # Active Bridge root: ~/.copilot-extensions/apps/agent-bridge (new footprint)
  # or ~/.agent-bridge (legacy footprint); `agent-bridge status --json` resolves
  # the live port and reports `worktree_record_writer.installation_root`.
  agent-bridge status --json  # marketplace-isolation: allow deployed-runtime-diagnostics
  ```

On migrated new-footprint hosts (`~/.copilot-extensions/install-footprint` =
`new`), confirm `agent-bridge status --json` reports `"ready": true` with
`worktree_record_writer.installation_root` under `apps/agent-worktrees`, and
run `python3 tools/runtime_smoke_test.py --json` from a local
`copilot-extensions` checkout root to cross-check Bridge live sessions against
local mux sessions. During `worktree-manager footprint migrate`, Bridge is
deliberately not auto-stopped — confirm `"live_host_count": 0` and run
`agent-bridge service stop` before `--apply` (then `agent-bridge service start`
afterward).

**Repairing a broken/never-ran auto-start task (one self-elevating command,
operator-directed only).** A
stale **S4U/boot** task that never launches (`LastTaskResult = 267011` /
`SCHED_S_TASK_HAS_NOT_RUN`) can't be rewritten by a routine non-elevated update
(that's *why* updates leave it untouched). Fix it once with the self-elevating
repair script -- it removes the stale task and registers the clean
**interactive AtLogOn** task, **without** starting an elevated daemon. It
prompts for UAC **only when actually needed** (i.e. an existing **S4U/boot**
task must be removed -- that requires admin); if the task is already a healthy
non-elevated interactive one (or absent), it does its work with **no UAC** and,
when nothing needs fixing, no-ops:

```pwsh
# from a normal (non-elevated) shell -- it raises its own UAC prompt
pwsh -File <plugin>/scripts/repair-scheduled-task.ps1
```

It reuses the existing task's action verbatim (the version-stable
`start-agent-bridge.ps1` supervisor pointer), so only the logon mode changes.
The repaired task starts the daemon at your next logon; meanwhile the daemon
self-heals on demand (any payload-local bridge command boots it), so there's no rush.
Prefer the default interactive AtLogOn task; only opt into headless S4U
(`install.ps1 provision -NonInteractive`, elevated) for an always-on box reached
over SSH/RDP with no persistent interactive session -- and know S4U can silently
fail to acquire the logon token (the 267011 case). (`agent-bridge-elevated` is a
*separate* task for the elevated sub-daemon and is recreated on demand -- leave
it alone.)

## Related skills

- the `agent-bridge` skill -- the CLI/service reference (same plugin).
- `agent-codespaces:codespaces-lifecycle` -- CodeSpace ssh/list/stop/delete +
  rescue when the CodeSpace itself is broken (not the resume-race/relay-flap).
