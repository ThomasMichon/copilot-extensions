# agent-remote-driver

[Configuration and generated-state reference](docs/configuration.md)

## Independent Session Host application

The Python application is separate from plugin activation. The canonical
implementation is the [shared core distribution](../../libs/copilot-driver-core/README.md),
consumed by both this application connector and Bridge. Its explicit
headless entrypoint owns one child and exposes the reattachable, sequence/ack
ACP byte-stream broker:

```powershell
agent-remote-driver --support-json
agent-remote-driver --cwd <execution-workspace> --state-file <private-state-file> -- copilot --acp --stdio
```

The built application's ordinary installer also installs and globally enables
the small connector, preserving an explicit existing opt-out. The native CLI
loads local marketplace plugins by reference, so the installer retains immutable
connector generations outside retireable application slots. A foreign
marketplace binding refuses rather than being redirected.

The selected application starts one user-mode Driver service. It inventories
and relays independently owned Session Hosts; it does not own their conversations.
No Worktrees, Manager, Dispatch or Bridge runtime is required on that target.
Its explicit commands are:

```powershell
agent-remote-driver service --support-json
agent-remote-driver service status
agent-remote-driver service ensure
agent-remote-driver service stop --instance-id <instance-id-from-status>
```

`status` is read-only. `ensure` reuses a healthy selected owner and can recover
after confirmed process exit. Partial startup or unknown process identity holds
the original attempt instead of launching a replacement. Output omits private
endpoint capabilities. The executing numbered runtime supplies the installation
root; a conflicting explicit root is refused.

`stop` requires the original instance ID returned by `status` and uses its
canonical native process registration, not a PID-only signal. A replacement,
duplicate or unresolved owner is not stopped. Stopping this front door disconnects
its relays but does not stop independently owned Session Hosts or their Copilot
children. It does not disable the connector: a later explicit `ensure` or new
connector startup can start the service again. Native pinned retirement currently
requires Windows or Linux; other platforms refuse without signaling. Stopped
instance records remain available to their canonical artifact-cleanup owner.
Each Host launched through the installed application holds its own canonical
runtime retention lease until it exits, independently of this service. Stopping
the service therefore cannot make a live Host's code eligible for reclamation.
Explicit staging remains usable without claiming completed installation.
The installed launcher's explicit uninstall route runs under isolated managed
base Python, before target-venv launch or runtime retention:

```powershell
agent-remote-driver uninstall --workspace <new-external-workspace> --instance-id <instance-id-from-status>
```

The workspace must be an absolute ordinary path outside the installation, with
an existing parent. It retains original controls, profile wheels and transaction
evidence; do not overwrite or discard it after a partial or uncertain outcome.
After slot removal, a settled retry uses that same workspace and external Python:
`<base-python> -I -B <workspace>/packet/install.py uninstall --workspace <workspace> --instance-id <original-instance-id>`.
Legacy runtime removal is not a substitute for this numbered application's
ownership contract. Service-removal custody keeps the existing
start lock through exact native retirement, canonical original-instance artifact
settlement and its caller's withdrawal. Unknown or nonsettled cleanup blocks that
caller without a retry or a sweep of other services. New service endpoint files
live directly in the already constructed bootstrap directory; original-layout
observations remain readable without inventing directory-cleanup receipts.
Connector withdrawal disables native live discovery, unregisters only its owned
marketplace and retains connector files for already-running clients. The external
removal coordinator composes these owners with the installer's retained packet
and original publication/cleanup receipts. Its journal records original native
identity and intent before effects. Service or connector intent without a settled
record holds as uncertain and is never replayed. Known settled phases use their
original evidence, while service-start and connector-activation custody span
filesystem withdrawal and reclamation. Independent Host references still refuse
reclamation, including finished registrations whose artifact owner has not yet
settled. That owner uses its original canonical receipt; removal does not sweep
or take over another Host. The reference check repeats inside exclusive runtime
custody before deletion. Uninstall retains connector generations and user state;
it does not terminate independent Hosts to force reclamation. Missing original
service evidence, changed selection or malformed saved snapshots refuse before
new effects. It cannot retrofit removal receipts onto older completed slots.

For this installed connector, extension startup performs one bounded ensure
through its installer-published binding and canonical retained-runtime launcher.
It does not search PATH, download packages, reinstall the plugin or retry an
uncertain launch. A connector installed by itself, without that application
binding, keeps its existing SDK behavior and does not provision a service.
Application installation and plugin activation therefore remain distinct.
The source packet and its production caller-Job qualification are described in
[the test guide](../../TESTING.md); contained functional checks do not prove
survival after all caller Jobs close.

The executing entrypoint advertises its support; package versions are not
capability evidence. This headless entrypoint supports TCP frames and optional
[`acp.v1`](docs/session-host-websocket.md) WebSocket access to that same broker
with `--ws-port 0`. The default receiving archive stays TCP-only; an explicit
WebSocket export carries the same locked distribution as the ordinary application.
Ordinary ACP launches always require the private state record's `nonce` for
TCP attachment; it is generated when omitted and shared with the WS listener.
The Python launch helper returns it on `HostHandle` without including it in
the handle's diagnostic representation. Only explicit legacy execution retains
optional authentication.
The ordinary app and compact receiving archive also provide explicit headed
execution inside a caller-owned terminal or mux pane:

```powershell
agent-remote-driver --mode headed --session-id <native-session-id> --attempt-directory <original-attempt> --state-file <private-state-file> --cwd <execution-workspace> -- copilot --session-id <native-session-id>
```

The core retains its launch-injected SDK extension in that original attempt,
owns the exact native child and exposes the same broker after native PID/session
binding. The ordinary app can add `--ws-port 0`; the compact archive remains
TCP-only. `prepare_headed_command` retains a content-addressed receiving core
and selects a physical base interpreter before caller launch, without retaining
the caller's venv. It does not allocate a workspace, mux or second launch journal.
This coordinator is available explicitly; Manager, Worktrees and headed Bridge
caller convergence remains in progress.

The original interactive seed stays in native argv and is never resent through
the SDK. Detach or SDK connection loss does not retire the native session;
connection loss reports `control_unavailable` and cannot re-hook automatically.
Explicit authorized stop addresses the retained native child, never a mux name.
Native creation, SDK binding, input readiness, prompt acceptance and restoration
are distinct; complete history restoration is not qualified by this entrypoint.

For the common headed broker, `running` means authenticated SDK binding, not
startup input readiness. A capable executing adapter advertises
`_meta.inputReadiness: { version: 1, method: "copilot-driver/input-status" }`
in `initialize`. That read-only request requires the bound `sessionId` and
returns the same identity, `startupSeed` (`pending`, `observed`, or
`not-requested`), `startupTurn` (`pending`, `active`, `idle-observed`, or
`not-requested`), and separate `nativeSend`/`prompt` readiness states
(`pending`, `ready`, `busy`, or `unavailable`). An observed seed permits native
enqueue/steer; an ACP prompt additionally requires a subsequent native idle
observation to avoid mixing its output with the original turn. These are
startup admission observations, not successful turn completion, complete
pending-work evidence or history restoration. No requested seed means
`not-requested`, not a claim that a resumed conversation is empty or idle.

Unresolved startup refuses controlled input before dispatch with code `-32002`,
without revoking control or consuming the one-time launch-seed observation.
Later human input still revokes control, including identical seed text.
The retained client observes advertised readiness for up to five seconds
before its one send; a startup-only timeout reports that no prompt was
dispatched and permits a later explicit request on that same connection.
It never replays a possibly accepted send. Missing readiness metadata preserves
the legacy native-send contract for retained peers, whose startup ordering
remains unqualified; unknown versions, malformed status and identity changes
refuse before dispatch. The auth-state v1 snapshot and freeze/expiry semantics
are unchanged, and reading readiness cannot thaw a frozen controller.

Local launches export the core into their retained runtime directory
and execute it with a physical base interpreter, independently of the caller's
venv. The same core can export a compact receiving zipapp without Bridge,
Worktrees or Manager. The application uses the existing wheel/application-project build owner.
Plugin enablement alone does not install its application runtime.

Original keyed Bridge launches use a private, launch-scoped live admission
channel. The retained Host asks its original caller to recheck the same operation
journal and exact execution context before child creation; no receipt replaces
that check, and neither Bridge nor its venv enters the Host's executing closure.
The bounded channel can finish original late readiness after a frontend timeout.
Caller loss, changed custody or refusal prevents child creation and does not
permit another launch.

New ACP Hosts survive detach and caller loss. They exit with their child or
an explicit caller stop. Automatic idle retirement is unavailable until complete
structured pending-work evidence is qualified; a legacy boolean status does
not establish an empty task, agent or schedule set. Explicit legacy receiving
adapters preserve the old disconnect contract and refuse unsupported original
local startup custody. No installed or retained session is migrated.
The legacy receiving entrypoint advertises only legacy lifetime and TCP.
An explicit ACP lifetime or WebSocket request refuses before launch rather
than being silently reinterpreted as legacy execution.

### Optional headless SDK provider

The ordinary application's explicit `sdk` dependency extra adds the public
Python SDK provider. It requires an already-selected Python 3.11+ interpreter;
the base core and native-ACP default retain Python 3.10 support. Construct the
extra through the existing wheel-first application/profile owner. No interpreter
or SDK is downloaded at launch. The currently qualified dependency is SDK
1.0.27; the extra does not silently select a newer, unqualified SDK.

```powershell
agent-remote-driver --backend sdk --cwd <execution-workspace> --state-file <private-state-file> -- copilot --headless
```

Select the actual optional application's entrypoint, not the compact export or
the base-interpreter local launch helper. `--support-json` reports
`headless_backends`; only an eligible executing application includes `sdk`.
The compact receiver remains native-ACP-only and refuses SDK selection before
child creation. Headed mode, legacy lifetime, native argv seeds/resume and native
idle-timeout flags cannot be combined with this provider.

The same Session Host owns sequencing, acknowledgements and frontend reconnect.
The adapter connects the public SDK to its exact owned native process, then
binds one conversation through ACP `session/new` or `session/load`. The launch
workspace and native MCP configuration are retained; nonempty ACP `mcpServers`
overrides are unsupported. Text prompts, streamed assistant/tool updates,
explicit cancellation and text-history restoration are supported. Restoration
with message attachments refuses instead of silently omitting those inputs.
Unknown native acceptance or observation loss disables further effects without
replay, fallback or another conversation. Existing callers are not migrated.

Native permission requests use ACP `session/request_permission`; only the
matching controller's explicit `allow-once` selection approves one request.
Managed-approval requirements remain pending rather than being bypassed.
`initialize._meta.userInput` is `unavailable`: this adapter does not invent an
ACP mapping for SDK user-input prompts. Such unsupported native interactions
can require explicit owner intervention; there is no approve-all default.

`initialize._meta.activity` advertises the additive read-only
`copilot-driver/activity` method, requiring the bound `sessionId`. Its result
separates `foreground: {known, state}`, `tasks: {known, items}` and
`schedules: {known, items}`. Items retain the public SDK's native fields,
including retained terminal tasks. Events invalidate cached inventory;
callbacks coalesce bounded work and racing/failed reads remain unknown.
A known read is not an atomic native idle boundary or proof of complete
observation. `automaticIdleRetirement` remains `unavailable`, including when
both lists are empty. Explicit transport close is not an observer-drain or
whole-session-settlement receipt, and does not qualify headed auth recovery.

## SDK extension

> A user-global Copilot CLI SDK extension that gives any `copilot` session
> baseline drivability -- attach to its live event stream, send/steer it, and
> abort its current turn -- from the moment it launches, with no dependency on
> agent-bridge, agent-worktrees, or any other coordination plugin being
> installed in that venue.

This plugin realizes the
[`cli-default-bridging`](https://github.com/ThomasMichon/copilot-extensions/blob/dev/visions/cli-default-bridging/README.md)
vision's **remote-driver extension** concept: agent-bridge's own
`extensions/agent-bridge/` is narrower by design -- it was built for
*reporting on and lightly steering sessions a human already launched*, not
for driving one end-to-end. This plugin is the floor capability underneath
that: "can this session be driven at all," decoupled from any one
coordination layer's daemon or protocol.

The tool-free global extension joins without registering a permission handler.
It does not request that elevated SDK capability or automatically approve tool
permissions; ordinary native authorization retains its existing owner.

## What it does (and how to use it)

Installing and enabling `agent-remote-driver` (see *Install* below) makes
every subsequent `copilot` session on that machine/image write a small
**discovery descriptor** once its session id is known:

```
~/.copilot/remote-driver/sessions/<session-id>.json
```

```json
{
  "version": 1,
  "driverVersion": "0.1.0-dev1",
  "sessionId": "<session-id>",
  "pid": 12345,
  "host": "127.0.0.1",
  "port": 54321,
  "token": "<bearer token>",
  "controlProtocol": 2,
  "instanceId": "<extension-instance-id>",
  "controlToken": "<administrative re-hook token>",
  "cwd": "/path/to/checkout",
  "startedAt": "2026-10-03T04:00:00.000Z",
  "updatedAt": "2026-10-03T04:00:30.000Z"
}
```

Local processes use the loopback endpoint for observation. Control protocol
**2** additionally fences mutations with a driver claim: the descriptor
includes `controlProtocol`, a per-extension `instanceId`, and a separate
`controlToken` for administrative grants/re-hook. Its storage schema `version`
remains 1. Keep the descriptor private: possession of its administrative
credential authorizes deliberate ownership transfer.

| Endpoint | Method | Purpose |
|---|---|---|
| `/health` | GET | `{ok, sessionId, pid, control}` -- identity and credential-free ownership state |
| `/events` | GET | Server-Sent Events stream of every SDK event, from the moment of attach forward |
| `/control/claim` | POST | `{target, ownerId, controlToken}` -- claim an available generation |
| `/control/re-hook` | POST | Same shape -- explicit administrative transfer with a fresh claim |
| `/control/release` | POST | `{lease, sequence}` -- compare-and-release the current claim |
| `/send` | POST | `{lease, sequence, content, mode?}` -- owner-only send |
| `/steer` | POST | `{lease, sequence, content}` -- abort, revalidate ownership, then send |
| `/abort` | POST | `{lease, sequence}` -- owner-only abort |

Token-only mutations from older clients fail explicitly; they do not bypass
the ownership fence. Existing read-only discovery/listing remains compatible.

Explicit launch controllers can use `createStartupSession` from
`extensions/agent-remote-driver/startup-client.mjs`. It admits initial control
only while the freshly observed driver still awaits its first explicit
re-hook. The grant compares that same generation, so intervening human input
or another grant refuses it. This is not a reconnect/recovery grant. Sends and
aborts serialize on the original claim; any failed or uncertain effect holds
the adapter without automatic replay or re-hook. Deliberate later takeover
continues to use the standalone administrative helper below.

The old curl snippet below illustrates observation/header handling and the
**rejected legacy mutation shape**: its `/send` request now returns `409`
because no claim is supplied. Use the standalone helper for control.

```bash
descriptor=~/.copilot/remote-driver/sessions/<session-id>.json
base="http://$(jq -r .host $descriptor):$(jq -r .port $descriptor)"
token=$(jq -r .token $descriptor)

curl -s -H "Authorization: Bearer $token" "$base/health"
curl -s -H "Authorization: Bearer $token" -N "$base/events"
curl -s -H "Authorization: Bearer $token" -H 'content-type: application/json' \
  -d '{"content":"what is the current plan?"}' "$base/send"
```

### Human takeover and hooking back up

Targets start **human-held**, including after an extension restart. A root
`user.message` not correlated with an admitted remote send revokes the driver's
claim synchronously, before the bounded/lossy SSE forwarding queue. The
currently installed observer is registered before discovery is published.
Read-only observers stay attached; the session is not automatically aborted or
reset just because ownership changed.

This fences this HTTP driver's mutations **after the target processes the
input event**. It does not prevent physical keyboard submission or every other
native SDK client, and cannot undo a send/abort already accepted by the runtime.
Unknown provenance conservatively revokes control. Source labels are
attribution, not ownership credentials. Native input timing/source preservation
and full mux concurrency remain explicit validation obligations; fake-SDK
integration is not that proof.

Use the standalone helper; credentials are read from protected files, not
passed on the command line or printed:

```powershell
# Choose a task-private claim-state path, not the discovery descriptor.
node <plugin-root>\bin\control-session.mjs status --descriptor <descriptor-path>
node <plugin-root>\bin\control-session.mjs re-hook --descriptor <descriptor-path> --state <private-claim-state> --owner <driver-label>
node <plugin-root>\bin\control-session.mjs send --descriptor <descriptor-path> --state <private-claim-state> --content-file <prompt-file>
node <plugin-root>\bin\control-session.mjs steer --descriptor <descriptor-path> --state <private-claim-state> --content-file <prompt-file>
node <plugin-root>\bin\control-session.mjs release --descriptor <descriptor-path> --state <private-claim-state>
```

After human takeover, run **`re-hook` deliberately**, then resume sending with
the newly saved claim. It rotates the generation and credential even for the
same driver label; revoked credentials never regain authority. Reconnecting an
observer or retrying an old request does not re-hook automatically. `claim`
only acquires an available target after voluntary release; it cannot take a
human-held target or silently replace another live driver.

The administrative re-hook is a deliberate capability, not cryptographic
proof of a physical human gesture. Only share it with trusted controllers
authorized to make that transfer. Observation-only clients receive neither
the administrative credential nor the saved driver claim.

Commands sharing a private state file serialize with an exclusive local lock.
On POSIX the helper's replacement files request mode `0600`. On Windows
choose a parent directory whose inherited ACL is restricted to your user;
Node's POSIX mode argument does not establish a private Windows ACL. Do not
put descriptor or claim-state files in a shared artifacts/log directory.
The helper writes the next sequence and a pending marker **before** a mutation.
A lost response or refusal leaves that marker: never replay an uncertain
request. Inspect `/health` and its in-flight/generation state, resolve the
native outcome, and use deliberate re-hook instead. A live native operation
still settling blocks grants; ownership transfer does not cancel human work.
Native send/abort failure disables mutation until observation is re-established
by restarting/rejoining the extension; the helper cannot certify that recovery.

A crashed helper can leave `<state>.lock` with its PID and creation time.
There is no automatic stale-lock deletion: verify that its owner is gone before
removing that **specific** lock, preserve the pending state, and reconcile/re-hook.
PID reuse or uncertain liveness is not proof of a safe unlock. Do not reset the
session or delete its discovery/history to recover a driver.

An admitted operation consumes its sequence even when it fails. Replayed or
out-of-order sequences are refused. Steer checks the generation again after
awaiting abort, so takeover in that gap prevents the stale follow-up send.
Error responses label abort/send effects `not_started`, `dispatched` or
`completed`, without pretending that dispatched/accepted work was undone.

### Install

**Prerequisite: `"experimental": true`.** The Copilot CLI gates *all* SDK
extension loading on this one flag (an ambient, suite-wide requirement --
see e.g. `agent-worktrees`' `copilot-extensions-setup` skill), not something
specific to this plugin. Without it, `enabledPlugins` and
`extraKnownMarketplaces` resolve and the plugin shows as installed, but its
`extensions/agent-remote-driver/extension.mjs` is silently never launched --
no discovery descriptor, no error. Set it once per machine in
`~/.copilot/settings.json`:

```json
{ "experimental": true }
```

Enable the plugin wherever it needs to be present at launch:

- **A local machine or Dev Box image:** add it to the **user-global**
  `~/.copilot/settings.json`'s `enabledPlugins` (not a per-repo
  `.github/copilot/settings.json`) -- this is what makes it present
  regardless of which repo/cwd a given `copilot` invocation starts in,
  matching the vision's launch-time-presence requirement.
- **A GitHub CodeSpace:** list it in a `<repo>-harness`-style plugin's
  `codespacePlugins` manifest entry (see
  [`docs/patterns/codespace-repo-provenance.md`](../../docs/patterns/codespace-repo-provenance.md))
  so `agent-codespaces` injects it into the CodeSpace's own user
  `~/.copilot/settings.json` on connect -- no agent-worktrees or agent-bridge
  install needed in the CodeSpace itself.
- **A container:** the equivalent `agent-containers` venue-injection seam
  (same shape as the CodeSpace case).

```json
{
  "extraKnownMarketplaces": {
    "copilot-extensions": { "source": { "source": "github", "repo": "ThomasMichon/copilot-extensions" } }
  },
  "enabledPlugins": { "agent-remote-driver@copilot-extensions": true }
}
```

## Fleet hygiene (many parallel sessions on one machine)

A machine running a **fleet** of parallel agent sessions -- agent-dispatch
workers, several worktrees, several CodeSpaces/containers, each with its own
`copilot` process -- writes many descriptors into the same
`~/.copilot/remote-driver/sessions/` directory. Two structural facts mean
there is nothing for two sessions to **collide** over: each descriptor is
named by the globally unique session id, and each server binds an
OS-assigned ephemeral port (never fixed/shared/guessed). The real risk at
fleet scale is **accumulation and runaway resource use**, not collision, and
this plugin addresses both directly:

- **Stale-descriptor reaping, no separate daemon required.** Every new
  session sweeps the shared discovery directory at its own startup
  (`extensions/agent-remote-driver/registry.mjs`'s `sweepStale`), removing
  any descriptor whose process is no longer alive. A crashed session (OOM,
  `SIGKILL`, host reboot) never gets to run its own cleanup -- the *next*
  session to start reaps it instead, so the directory stays bounded across a
  long-running fleet with zero dedicated reaper process. This also covers
  orphaned write/claim **sidecars** (`sweepOrphanedSidecars`): a crash
  exactly mid-write (between creating a `.tmp` file and renaming it into
  place) or mid-reap (between claiming an entry and deleting/restoring it)
  leaves a credential-bearing file that isn't a bare `.json` descriptor and
  would otherwise never be swept by the main loop at all. A sidecar is
  reaped only once its OWNER pid -- parsed from the filename itself, never
  from the file's own JSON content -- is confirmed dead; while the owner is
  still alive it may genuinely be mid-operation. The filename is load-bearing
  here: a `.reap-claim.*` sidecar's content is the CLAIMED (already-stale)
  target session's own descriptor, so checking its content pid would make
  every live, currently-reaping claimant's own in-flight file look orphaned.
- **Heartbeat-qualified liveness, not bare pid-liveness.** A dead process's
  pid can be recycled by an unrelated later process, so a bare
  `process.kill(pid, 0)` check alone is not trustworthy at fleet scale.
  Every live session refreshes its own descriptor's `updatedAt` every 30s;
  a descriptor only counts as live when its pid exists **and** its heartbeat
  is recent (default: 90s, 3x the refresh interval). This is the same class
  of defense as `agent-codespaces`' Connection Owner process-birth-identity
  beacon -- a genuine cross-platform birth-time check is a named follow-up,
  not yet built (heartbeat freshness already closes the common case: a
  crashed pid being reused within one heartbeat interval is exceedingly
  unlikely).
- **One aggregated view, not N consumer-side scans.** `bin/list-sessions.mjs`
  sweeps + lists every live session in a single pass, with an optional,
  bounded-concurrency `GET /health` confirmation per survivor (max 8
  in-flight probes regardless of fleet size). A fleet controller should call
  this instead of re-implementing its own directory walk + per-session
  liveness guessing -- exactly the kind of duplicated-probe traffic that
  turns into a connection storm against a large fleet.

  ```bash
  node plugins/agent-remote-driver/bin/list-sessions.mjs            # human-readable
  node plugins/agent-remote-driver/bin/list-sessions.mjs --json      # machine-readable (tokens redacted)
  node plugins/agent-remote-driver/bin/list-sessions.mjs --no-probe  # skip the /health confirmation
  ```
- **Bounded, non-looping failure modes.** `MAX_SSE_CLIENTS` (16) caps
  concurrent `/events` subscribers per session -- a reconnect-storming or
  misbehaving caller gets a `503`, never unbounded resource growth.
  `MAX_SSE_BUFFERED_BYTES` (2MB) bounds the OTHER half of that same concern:
  capping client *count* alone does not cap memory if a single slow or
  non-reading client never drains its socket, since Node queues every
  `res.write()` regardless -- a client whose buffered backlog exceeds this
  cap is disconnected outright rather than allowed to accumulate an
  unbounded backlog. The driver server's own `listen()` is retried a
  bounded 3 times on a bind race, then gives up and degrades silently (the
  session still runs exactly as it would without the extension) -- it
  never retry-loops indefinitely.
  A crash this process catches (`uncaughtException`/`unhandledRejection`)
  still runs descriptor cleanup before the process exits -- its entry is
  gone immediately, not merely stale. A crash that bypasses all JS handlers
  entirely (`SIGKILL`, OOM-killer, host reboot) gets no such cleanup: its
  descriptor physically persists on disk until something actively sweeps
  the directory (the next session to start, or `bin/list-sessions.mjs`) --
  there is no background timer that deletes it on its own. What the
  heartbeat timeout actually guarantees is *correctness for a reader*: any
  sweep that runs, whenever it runs, will correctly classify that entry as
  stale once its last heartbeat is more than ~90s old, never "unbounded
  staleness before anyone notices" -- but the file's physical removal still
  depends on a sweep actually happening.
  `SIGINT`/`SIGTERM` handlers remove themselves and re-raise the signal
  after cleanup, so Node's default termination still actually happens
  (a listener alone would otherwise suppress it and leave the heartbeat
  timer re-creating the descriptor it just removed).
- **No TOCTOU between a sweep's staleness snapshot and its delete.** A sweep
  lists descriptors as a snapshot, but the owning session can legitimately
  refresh its heartbeat before the sweep acts on it. A plain re-read before
  deleting still leaves a narrower race (the owner's fresh rename could land
  between that re-read and the unlink), so `reapIfStillStale` instead CLAIMS
  the entry first -- an atomic `renameSync(path, claimPath)`, which cannot
  be interleaved with the owner's own atomic write -- then revalidates
  staleness against the claimed copy and only deletes (or restores it,
  losing the claim race gracefully) based on that. Neither a failed CLAIM
  (the rename to a claim path) nor a failed final DELETE (of the already-
  claimed, already-confirmed-stale copy) ever falls back to trusting that
  stale descriptor as a result -- a permission/I/O error at either step
  reports nothing usable rather than exposing a known-dead entry as "kept"/
  live, which would be worse than reporting nothing: a caller would probe
  or report a definitely-dead endpoint as if it were real. The heartbeat
  rewrite itself is also atomic (temp file + rename,
  `writeDescriptorAtomic`), so a concurrent reader never observes a
  half-written descriptor mid-refresh in the first place.
- **Forward-compatible with a future heartbeat-protocol change.** A
  descriptor with NO `updatedAt` key at all (as opposed to one present but
  unparseable) is treated as pid-liveness-only, never reaped on heartbeat
  grounds -- so an already-running session launched by an OLDER version of
  this plugin during a rolling update is never deleted just for predating a
  protocol change it was never taught to satisfy. Every descriptor this
  version of the plugin writes already carries `updatedAt`, so this case
  cannot occur today; it is pure forward-compatibility.



**Provides:**
- Launch-time baseline drivability (attach/send/steer/abort) for any
  `copilot` session this extension loads into.
- A discovery descriptor any external process can read with no shared
  daemon, registry, or protocol dependency.
- Fleet-scale hygiene: self-healing stale-descriptor reaping, heartbeat-
  qualified liveness, bounded per-session resource limits, and a single
  aggregation entry point (`bin/list-sessions.mjs`) -- see *Fleet hygiene*
  above.

**Does NOT provide (delegated elsewhere, or future phases of the same
effort):**
- **Complete native/mux arbitration proof.** The HTTP control surface now
  enforces generation-bound claims, observed human takeover and deliberate
  re-hook. Native source preservation, event timing, other SDK clients and
  raw mux keyboard writes are not certified by its synthetic tests.
  `cli-default-bridging` Phase 2's live-concurrency proof remains open.
- **The blocked-interaction escalation ladder** (pre-decide hooks, best-guess
  `ask_user` answers, elicitation decline, the `/clear`/`/exit` TTY command
  bridge) -- Phase 3 of the same effort.
- **Durable event replay across a reconnect.** `/events` streams forward from
  the moment of attach; it does not replay history. A real mux
  (`tmux`/`psmux`) session's own scrollback already gives reattach/replay at
  the terminal layer -- this extension does not reinvent that.
- **Cross-platform process-identity verification.** Staleness uses pid
  liveness + heartbeat freshness (see *Fleet hygiene*), not a true
  birth-time check -- a pid reused by an unrelated process within one
  heartbeat window (90s default) could theoretically produce a false
  "still alive" read. Named, not silently assumed solved.
- **Any coordination, registration, or heartbeat-to-a-third-party logic.**
  That is agent-bridge's own job if agent-bridge is present; this extension
  has no opinion about who, if anyone, reads its discovery descriptor.

**Assumes:** a loopback-capable environment (the server binds
`127.0.0.1` only) and a filesystem `~/.copilot/remote-driver/sessions/`
directory this process can create and write to.

## What's in this plugin

- [`extensions/agent-remote-driver/extension.mjs`](extensions/agent-remote-driver/extension.mjs) --
  the SDK namespace adapter, supplying one `joinSession` operation to the
  activation owner without requesting tools or a permission handler.
- [`extensions/agent-remote-driver/driver-extension.mjs`](extensions/agent-remote-driver/driver-extension.mjs) --
  the activation owner: ensures the selected service, sweeps stale descriptors,
  invokes the supplied join once, then publishes discovery and forwards events
  under the hot-potato discipline. The join operation can return Core's already
  joined registration/delivery connector instead of resuming the SDK again.
  Existing launches still use their independent Driver and Bridge entrypoints.
  An explicitly selected portable `driver-native-v1` launch instead uses the
  Core's staged connector and common headed adapter; this floor facade validates
  its original support root and remains passive without creating another SDK
  client, listener or service ensure. The optional portable preference defaults
  off and does not retire installed extensions.
  The separate explicit `driver-global-v1` contract makes this globally enabled
  entrypoint the actual sole SDK connector instead: it supplies Core's existing
  hooks and `/peer` through one join and binds the same native object to the
  headed adapter, without activating a staged extension. The selected global
  generation advertises support in `native-connector.json`; missing support
  refuses before native creation. Module root, live identity/PID, session/CWD
  and competing-sender checks remain mandatory. A failed join or lost binding
  never falls back or reconnects. Ordinary receiving does not select this
  optional contract automatically.
  The ordinary Driver application also rechecks an explicit global selection
  against the native CLI's actual `COPILOT_HOME`, normalized once (with `~`
  and relative paths expanded), before host dispatch. It
  requires complete activation evidence and one clean globally enabled Driver
  source. It also applies the containing checkout of the selection's launch
  directory: that checkout's `.github/copilot` enablement overrides and its
  merged marketplace declarations must still select the same Driver root. The
  launch directory is resolved first, so a symlinked subdirectory still finds
  its real checkout. A launch directory outside any Git checkout applies no
  project settings. When no settings declare the Driver's marketplace, the
  resolver's verified installed root stands. It does not scan other registered
  projects. Disabled, ambiguous or uncertain settings, a checkout marketplace
  override that moves or breaks the source, a relative original plugin root, a
  missing launch directory,
  settings that change between its two reads and a changed selected generation
  refuse without starting the host. This check does not enable a plugin,
  install a generation or add global prerequisites to ordinary and
  `driver-native-v1` launches. The standalone pre-uv receiver does not gain
  this application-side check.
- [`extensions/agent-remote-driver/driver-server.mjs`](extensions/agent-remote-driver/driver-server.mjs) --
  the dependency-free HTTP server (health/events/send/steer/abort, with a
  bounded `MAX_SSE_CLIENTS`), decoupled from the SDK so it is directly
  unit-testable with a fake driver.
- [`extensions/agent-remote-driver/session-driver.mjs`](extensions/agent-remote-driver/session-driver.mjs) --
  the SDK-free adapter preserving the HTTP `{content, mode}` interface while
  constructing SDK `{prompt, mode, source?}` sends and forwarding aborts.
- [`extensions/agent-remote-driver/driver-ownership.mjs`](extensions/agent-remote-driver/driver-ownership.mjs)
  and [`driver-control.mjs`](extensions/agent-remote-driver/driver-control.mjs) --
  bounded ownership reduction, fenced mutation, partial-effect reporting and
  root-input takeover, independent of the SDK and observer queue.
- [`bin/control-session.mjs`](bin/control-session.mjs) --
  standalone claim/re-hook/send/steer/abort/release with private pending state;
  shared [`control-client.mjs`](extensions/agent-remote-driver/control-client.mjs)
  supplies the checked loopback protocol boundary.
- [`extensions/agent-remote-driver/discovery.mjs`](extensions/agent-remote-driver/discovery.mjs) --
  pure helpers: descriptor path/shape, token generation, bearer-token
  verification, and the atomic (temp file + rename) descriptor writer.
- [`extensions/agent-remote-driver/registry.mjs`](extensions/agent-remote-driver/registry.mjs) --
  fleet hygiene: pid-liveness + heartbeat-qualified staleness, atomic-claim
  stale-descriptor reaping (no TOCTOU), and the aggregated live-session list.
- [`extensions/agent-remote-driver/lifecycle.mjs`](extensions/agent-remote-driver/lifecycle.mjs) --
  SDK-free process-lifecycle helpers (bounded retry, remove-then-reraise
  signal cleanup, a start/stop-able interval timer), every dependency
  injected so each is independently unit-testable without a real SDK
  session, real OS signals, or real timers.
- [`bin/list-sessions.mjs`](bin/list-sessions.mjs) -- the one aggregation CLI
  a fleet controller should use instead of its own directory scan + probes.
- [`tests/`](tests/) -- `node --test` coverage for all of the above.

Standalone CLI failures have [private command error evidence](docs/command-error-evidence.md)
in prepared payloads. The optional error-status metadata does not change control
ownership, partial-effect or no-replay semantics.

### Testing the global connector

The optional `driver-global-v1` controls require the selected global
generation's contract declaration before launch, reject legacy or missing
support, and preserve the original admission command without adding a staged
connector argument. The Node packet exercises global and staged entrypoints
through their shared activation owner, including failed joins, activation
cleanup, incomplete global resources, module/PID mismatch and competing
senders. `test_sdk_compat.py` imports the materialized global entrypoint
against a synthetic SDK and loopback Host. `test_packaged_connector.py` builds
an sdist, removes its construction tree, builds the wheel from that sdist and
executes the wheel's global entrypoint; positive and wrong-PID controls
require exactly one SDK join and no fallback. These are explicit integration
controls, not additions to the required unit-only packet. They do not qualify
real CLI lifecycle or installed adoption.

## Troubleshooting, contributing & issues

- **No discovery descriptor appears for a session.** Confirm
  `"experimental": true` is set in `~/.copilot/settings.json` -- the CLI
  silently never launches ANY SDK extension without it (no error either; see
  *Install* above). Then confirm the plugin is actually enabled at the scope
  that session loaded from (`~/.copilot/settings.json`
  for a plain local launch; the venue's own injected user settings for a
  CodeSpace/container) -- extensions do not load retroactively into an
  already-running session, and this one does not auto-load in ACP mode
  (extensions never do, regardless of this plugin).
- **A request gets `401`.** The bearer token in the descriptor file must
  match exactly; re-read the descriptor rather than caching an old token
  (sessions do not reuse a token across restarts).
- **A mutation gets `409`.** Read its `code` and fresh `/health` state.
  A missing/stale claim, replay, human takeover or an in-flight control is
  not permission to retry blindly. Deliberate re-hook uses the administrative
  credential and fresh generation; token-only legacy clients must migrate.
- **A mutation gets `503` or `502`.** Input observation may be unavailable,
  source tracking may be full, or a native operation's outcome may be unknown.
  Preserve pending state; reconcile/re-establish native observation rather
  than treating connection loss as safe idle. See *Human takeover* above.
- **The discovery directory keeps growing / an entry outlives its session.**
  Every new session self-heals this at its own startup (see *Fleet
  hygiene*); it is not a sign of a leak by itself. A dead entry's physical
  removal still waits for an actual sweep to run (another session starting,
  or `bin/list-sessions.mjs`) -- seeing one persist with no new session and
  no `list-sessions` run in between is expected, not a bug. Only report an
  entry that survives an actual sweep (confirm by starting a new session or
  running `bin/list-sessions.mjs` and checking it's still there) with a
  genuinely dead process past its heartbeat-timeout window (default 90s) --
  that is a real `registry.mjs` bug. Don't hand-delete the file as a
  workaround either way; a real sweep would have removed it correctly on
  its own.
- **`bin/list-sessions.mjs` exits 1 with "could not read the session
  registry."** The discovery directory itself is inaccessible (permissions,
  a disk/mount issue) -- distinct from a genuinely empty fleet, which exits
  0 and prints "No live agent-remote-driver sessions found." A sweep inside
  a running session degrades the same way (logged, non-fatal; the session
  itself still runs normally) rather than crashing.

Contribute through this repo's normal worktree/PR flow (see
[`CONTRIBUTING.md`](../../CONTRIBUTING.md)); file issues against
[`ThomasMichon/copilot-extensions`](https://github.com/ThomasMichon/copilot-extensions/issues).
