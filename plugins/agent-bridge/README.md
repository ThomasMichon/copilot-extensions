# Agent Bridge

[Configuration reference](docs/configuration.md)

### Single-attempt decisions

`POST /api/v1/decisions/ask-once` is an authenticated explicit read of the
configured decision backend. Its JSON body uses `context`, `questions` and
optional `model` like `/api/v1/decisions/ask`, with `timeout_ms` from 250 to
2500 (default 2500). The deadline includes time queued behind another request,
startup and I/O. The service sends at most one decision request; it never
retries or chooses a fallback model. Invalid input is rejected before
starting the decision client.

A timeout or upstream stream failure may leave subprocess cleanup running.
The resident client keeps that stream fenced until cleanup settles; subsequent
requests do not resume a partially read frame. Normal Bridge shutdown also
joins the original cleanup and reports an unconfirmed shutdown as a warning.
The deadline applies to the inference response, not to process retirement
or to the host's independent shutdown or takeover deadline.

### `[DATA]` / `[PROC]` CLI Convergence (`agent-cli-core`)

Behind KillSwitch GUID `6c2e94b1-8d37-4f52-a190-3e7b5c8d2a14` (and subsystem
`agent-bridge`):
- **`[DATA]` streaming (`--format {table,json,jsonl}` & `feed`):** `sessions`
  supports `--format {table,json,jsonl}`, and `feed <session_id> [--after <id>]
  [--limit <n>] [--follow]` (or `session feed ...`) streams structured turn
  events as NDJSON/JSON/table.
- **`[PROC]` previews, idempotency, & `$CE_JOB_ID` capture:** `create`, `send`,
  `stop`, and `end` support `--dry-run` plans; `send --key <k>` enforces
  OS-locked SQLite-WAL receipt replay and parameter-mismatch rejection; and
  `create` records `$CE_JOB_ID` emergent `bridge-session` artifacts.
- **Noun-verb & `MIGRATION_MAP` re-learning:** `session <verb>` routes to
  canonical session commands, while legacy aliases (`list-sessions`,
  `session-list`, `session-peek`, `session-send`, `session-stop`) emit
  `[CLI-RELEARN]` on `stderr` and forward automatically.

The payload's required-context dispatcher retains terminal entry failures through
the [shared native command evidence owner](../../libs/process-telemetry/README.md#native-error-only-support).
The payload-local five-resource closure is loaded only after failure, in the
existing shell process. No application streams, arguments, stdin, environment
or opaque exception values are archived. Causes are fixed classifications;
an unhandled PowerShell exception has an unknown recorded exit result, while
the original exception still determines the process result. Missing assets or
unavailable storage leave the primary error/result intact and add an unavailable
evidence hint. Successful dispatch adds no diagnostic process or storage work.
The [shared reader](../../libs/payload-invocation/README.md#command-error-entry-support)
discovers these records from a fresh process. POSIX retains `exec`: after
successful kernel replacement, error observation belongs to the receiving
runtime. This does not claim capture of every receiving-runtime report,
legacy/service entry, hard kill or failed kernel replacement.

`list` provides a project-scoped conversation inventory, including dormant
session-backed worktrees. Use `list --active --all-projects --json` (local
host), `list --active --fleet --json` (fleet-wide), or repeatable `--host`
selectors for fleet discovery; the legacy `live-sessions` CLI listing is
retired in favor of `list` and `show`. Both preserve source failures and
host-qualified routes. See [conversation inventory](docs/target-inventory.md#conversation-inventory).

`show ID --json` selects one conversation from that same inventory by its exact
workspace, native-session, registration or managed-session identity. Project,
machine, namespace and explicit-host scope match `list`. It preserves partial
source evidence and refuses ambiguous matches; it never creates, resumes or
hydrates a conversation. Inspection requires `bridge_inventory: 2` for
alias-preserving identity support; version 1 remains supported for `list`.

Plain `send ID PROMPT`, `read ID` and `wait ID` use that exact, project-scoped
identity by default, without ensuring a service or resuming a dormant session.
Use `--legacy-selector` for prior ordinary profile/session matching and effects.
Explicit specialized delivery, history, receipt and attention options retain
their existing operations; `--bridge` explicitly forces exact selection.
Unsupported exact-provider contracts refuse without automatic legacy fallback.
See [ordinary selector defaults and legacy support](docs/target-inventory.md#ordinary-selector-defaults-and-legacy-support).

`sessions` lists the union of managed sessions, extension registrations,
Session Hosts and workspaces, including local registered repositories that do
not expose an agent. `--json sessions` preserves the legacy managed-record array;
`--json sessions --all-sources` selects the typed catalog envelope.
`sessions --owned-only` selects the managed-only text view. The HTTP sessions
API is unchanged. Source availability
and cold workspaces are not proof of a functioning native receiver.
`targets --json` provides the service's target inventory without local
completion. Neither listing launches a conversation. Workspace-handle operations can
hydrate missing Bridge metadata from the authoritative head; dormant raw sends
require explicit resume. See
[target discovery and hydration](docs/retained-acquisition-writer.md#target-inventory-and-metadata-only-lookup).

For a known local PSMux instance, `targets --discover-mux SESSION INCARNATION --json`
adds `sources.pinned_mux` to the listing. Supply the session and `$id:created`
from the workspace owner, not a Bridge registration. Set `PSMUX_DATA_DIR` to
that owner's absolute data directory and `COPILOT_DRIVER_PSMUX_NAMESPACE` to
the matching namespace. The CLI probes its own runtime's Driver for
`psmux-observe-pinned` before reading. An older or unavailable reader yields
unavailable evidence, never an unpinned query. A match observes only the mux:
the agent route stays unresolved and no target handle is added. This local
option cannot be combined with `--refresh`; the daemon API is unchanged.

Exact-session `status/inspect --json` provides
[layered read-only inspection](docs/transport-diagnostics.md#exact-session-inspection)
through the standalone Core without attaching another controller or adding a
poller. Liveness, semantic evidence and unavailable-provider results stay distinct.

The optional [known-session semantic observation/history reads](docs/session-observations.md)
reuse admitted retained event logs without starting an actor. Runtime capability
negotiation, partial coverage and cursor/lifetime qualification remain explicit.

The separately negotiated [owner-membership feed](docs/owner-membership.md)
projects actual committed Bridge records without becoming another custody ledger.

Ordinary Bridge commands without a scoped installation follow the selected
footprint for session and provider state. A retained app slot or explicit
`AGENT_BRIDGE_INSTALL_DIR` (or `AGENT_BRIDGE_HOME`) keeps its own scope;
`AGENT_BRIDGE_CONFIG_DIR` still selects a separate config/state directory.
Provider discovery and cache invalidation read the same selected Worktrees
registry, including for a separate `AGENT_HOME` profile. A relative Bridge
install or home override that names `apps/agent-bridge` uses the sibling suite
registry relative to the command's working directory, just like Bridge state.

Native `uninstall` removes explicitly named runtime slots, snapshots, selectors,
generated resolver files and deployment metadata, rather than treating the
installation root as disposable. Configuration, databases, authentication,
sessions, logs, route/PID receipts and unknown files are retained by default.
Removal admission uses the prepared managed installer helper, including UV cached
under the addressed installation's `tool` directory. It never acquires prerequisites
or falls back to PATH Python; the executable and its prefix closure must remain
outside the removed runtime. Missing prerequisites refuse removal, including dry-run.
The existing POSIX STOP admission still requires Linux `/proc` and pidfds; macOS
retains that refusal after interpreter admission rather than bypassing process custody.
`--purge` / `-Purge` remains explicit and retains transaction coordination.
Dry runs do not stop processes or remove files. Unattributed processes,
foreign manifests, linked roots and live child transports refuse removal.
The adapters use the shared finite-removal owner described in the
[install contract](../../docs/install-contract.md). Released runtime lease
registries remain in place; held construction, retention or publication
custody refuses removal.
This is not acceptance evidence for uninstall/reinstall around a running session
or reconnecting SSH transport.

The optional local `account-relay.json` policy enables a separate **account-only**
listener under this daemon's existing lifecycle. See the
[source/worker contract](../agent-index/docs/account-relay.md). Do not
forward the legacy relay as an account-scoped endpoint or infer credential
permission from ordinary Bridge/Gateway membership.

The finite [source-account file adapters](docs/source-account-file-auth.md)
can acquire a declared HTTP source lease and renew an existing approved POSIX
native plaintext account slot. They remain unactivated source APIs, not a
renewal daemon, new login flow or native execution auth-wait implementation.

Persistent inter-agent communication service for Copilot CLI. One instance per
machine, providing session management, SSE event streaming, live-session
messaging, and agent subprocess spawning across local, SSH, CodeSpace, and
container venues.

An explicitly configured, already-running remote ACP server is also a client
target: see [experimental remote ACP](docs/remote-acp.md) for the neutral
qualified HTTP/2/SSE + WebSocket profile, scoped authentication, headless
approval contract, and connection-only ownership boundary. Named and secure URL
targets share one policy catalog; enabled plugins can contribute inert target
requirements while adopters retain instance and credential-source bindings.

Supports **Windows** and **Linux/WSL** (macOS planned).

On Linux, `agent-bridge service enroll-boot --dry-run` previews the scoped
systemd user unit for a selected standalone application. Omit `--dry-run` to
enable it for `default.target` without starting, stopping, or restarting the
running Bridge. The legacy boot unit must already be disabled or absent. The
new unit follows the published application launcher and retains `KillMode=process`.
Enrollment accepts a root-owned distribution-wide `TimeoutStopFailureMode=abort`
policy in the standard user unit directory; other drop-ins remain unsupported.

The POSIX systemd unit starts the installation-local `bin/start-agent-bridge`
binstub, not a version-pinned console script. It uses the canonical
current/last-known-good/completed-slot resolver, then asks prepared UV to select
that exact application interpreter without downloads or ambient Python.
The generated binstub retains the setup-selected UV directory for a manager
whose login-independent PATH omits it; it does not search for Python or acquire UV.
Installation/update publish the complete executable atomically; stamping does
not rewrite the service entrypoint or erase its prepared UV binding.
Missing prerequisites fail before application code; explicit installation
management owns preparation. The binstub execs the worker in place, preserving
systemd's main PID and `KillMode=process` session-host survival. Windows scheduled
startup retains its existing launcher pending separate migration.
The unit emits `WorkingDirectory` as a systemd scalar, not a quoted shell word.
A final `/.` preserves roots ending in a backslash or space without triggering
unit-file line continuation or whitespace trimming.
During UV selection, the shared native-child owner retains the selector group
for at most five minutes and retires it if the launcher exits. After selection,
the same process adopts and settles that child through the prepared custody
archive before execing the worker; no selector guardian remains with the
application, and older runtime slots need not provide the custody implementation.
Selection channels and logs are unlinked after their owned descriptors open,
so both successful starts and rejected selections leave no temporary files.
The producer resolves its private temporary directory physically before native
admission, supporting symlinked temporary parents without depending on `CDPATH`.
Uninstall admission preserves literal POSIX backslashes in installation roots;
separator and drive normalization applies only on Windows.

Ordinary ACP launches honor Copilot's native live update preference; Bridge does
not add `--no-auto-update` unconditionally. Explicit caller opt-outs remain
effective, and isolated acquisition/tests keep their own controls. See
[live CLI update controls](../agent-machines/docs/copilot-cli.md) for the
operator workflow; Agent Machines is optional, not a Bridge launch prerequisite.

New-session ACP/CLI preferences are readable and explicitly writable offline
with `config session-mode`. Operator policy can be global, venue-scoped or
repository-scoped; missing policy defaults to ACP without a mode-choice prompt.
See the [session-mode schema and commands](skills/agent-bridge/references/session-mode.md).
Existing sessions and their launch/authentication owners are unchanged.

The interactive extension's [retained SDK consumer](docs/retained-sdk-consumer.md)
is explicitly opt-in. Legacy defaults are unchanged; selected retained delivery
requires HTTP 50 recovery plus `compatible_native_inbox: 1` from the actual
serving daemon and never silently downgrades or resends an ambiguous original.
Native qualification and installed adoption remain separate.
An original headed-core launch can also select it with its private client
declaration. Ordinary receiving uses the already-joined public SDK session;
private controller ownership, installation identity and process birth are not
messaging prerequisites. Mutation controls and session lifecycle retain their
independent owners. Ordinary launches without that declaration keep their
existing selection.

Registration and delivery implementation assets are owned by the
[independent Core](../../libs/copilot-driver-core/README.md). The existing Bridge
SDK entrypoint is a thin adapter to that same closure in source, released and
portable receiving layouts. Native plugin-root checks still bind the adapter's
actual root; there is no additional extension activation or service prerequisite.

The interactive extension also offers a bounded
[post-tool pending-input notice](docs/retained-sdk-consumer.md#post-tool-pending-input-notice).
It is a steering hint, not a consumption receipt, fallback delivery or native
qualification.

Remote credential-relay admission and persisted-session reconnect use
`timeouts.session_host_ready` (90 seconds by default) as a bounded readiness
budget, including fresh SSH establishment and retries. Each probe receives
that budget rather than a separate five- or ten-second transport ceiling;
the outer monotonic deadline cancels an unfinished probe and awaits its owned
process cleanup. The remote ping still requires the exact relay `pong` within
three seconds once the command runs. Inconclusive readiness remains a failure;
periodic supervisor probes retain their existing transport-error health-hint
semantics and a bounded execution budget. This is startup/readiness policy,
not a turn execution timeout or a progress-renewed communication clock.

Remote Bridge carriers have a separate, bounded 60-second initial HELLO
allowance, including the remote management launcher's cold start. Bridge does
not inherit the shared transport's shorter handshake default. Remote command
HTTP observers include that startup allowance in addition to the selected
operation/reply budget; startup does not extend an admitted operation's own
deadline or authorize replay after an uncertain result. Explicit carrier
handshake overrides remain effective. This initial-frame allowance is not
progress-aware startup negotiation or a change to the shared SSH transport.

The delegated writer-generation observation in `/health` remains read-only.
Linked slots and failed slot-path inspection produce an unknown generation,
not a certified build or an unhandled traversal error. Observation never
starts or repairs the delegated writer. The serving watchdog polls
`/health?probe=liveness`, which answers constant fields from the event loop
and performs no writer, slot or carrier observation, so an idle daemon no
longer repeats that filesystem work on every watchdog tick.

Standalone installer helpers use the prepared managed interpreter declared by
`installer-instance-python-version.txt`, not an installed application, signed
base or PATH Python. Explicit setup retains the existing UV prerequisite owner
before preparing that helper; inspection never acquires prerequisites.
POSIX root normalization is native and preserves lexical path semantics before
Python is available. The Windows native driver's selected interpreter and
closed-wheel input remain their existing owners' bindings. Windows checkout snapshots
retain the standalone helper/support closure. See the
[bootstrap qualification guide](https://github.com/ThomasMichon/copilot-extensions/blob/dev/plugins/agent-bridge/tests/README.md) for the finite source controls;
these are not installed-service or full-adoption evidence.

Standalone application construction uses the shared managed/signed constructor
with its own Python requirement and the prepared UV selection, isolating foreign
interpreter and UV project selectors while restoring the caller's environment.
Package-index discovery uses the canonical configuration reader rather than
ambient pip. It preserves the package caller's working directory, explicit UV
configuration and active-environment pip configuration. Completed-slot reuse
does not need package-index discovery.

Windows installation captures unavailable optional Python-launcher versions as
verbose diagnostics, not install failures. Signed-base discovery stops at the
first accepted candidate and reuses it only within that installer process,
checking its existence and Authenticode signature on each use. An unsuccessful
lookup is not cached, and required native-operation failures remain visible.

On Windows, the installation-context helper and session writer first use the
installer-selected, completed Bridge environment as an offline bootstrap
handoff. A namespaced receipt pointer locates its canonical Bridge installation
without using receipt contents as admission or falling back to the legacy root.
Explicit SDK context/root arguments take precedence over ambient hints.
Context-free SDK actions ignore unrelated ambient context hints.
Without a context or prepared legacy helper, a bounded lookup of existing
installation receipts can locate the owning payload's cell; ambiguous matches
are never guessed. The declared uv fallback remains available. This locator
does not replace SDK admission.
Helpers run only isolated stdlib; the SDK still validates installation
and context ownership before application dispatch. Cold helpers use the exact
uv-managed CPython declared in `payload-invocation.json`. Neither path selects
the first Python on PATH, downloads Python or synchronizes dependencies.
Missing both prepared inputs is an actionable prerequisite failure.
Session-guidance rendering explicitly uses context-free bootstrap selection, so
stale or foreign inherited context cannot block its payload-local catalog.
Context-addressed SDK calls retain their strict installation checks.
Raw receipt inputs receive the SDK's single environment-token expansion;
already-normalized status and probe paths are not expanded again.

Windows selector subprocesses use the packaged, ahead-of-time bootstrap capture
host before the Python worker exists. Its strict Job remains owned by the
original PowerShell caller; caller death or bounded cleanup retires selectors
and their descendants. No compiler runs during installation or invocation.
The selector host does not replace SDK admission or the worker's own lifetime.

Explicit install/update/provision prepares the cold declaration after native
admission and the initialized uv prerequisite owner. Closed-wheel installation
instead carries its supplied Python only within the transaction, restores the
caller's selection and validates the completed runtime handoff before publishing
success. It performs no additional interpreter download. An initially cold
source driver retains its documented Python 3.11+ seed requirement. POSIX,
remote-carrier launchers and installed hosts are not migrated by this source fix.

Both installers identify install/update with one ordinary progress line instead
of a blank/banner/blank block. Standalone output retains the action name; an
existing timed parent renders that line as running progress, not completion.
Other diagnostics and empty lines are not filtered.

Both installers co-deploy the canonical Python runtime resolver and its lease
and construction companions into the Bridge installation's `scripts/` directory,
alongside the existing native-shell resolver deployment in `bin/`. Native
service worktree-owner launches therefore do not require an interactive `PATH`
or a helper inside the Worktrees installation. Legacy owner selection still
requires a completed runtime slot and refuses retired installation ownership;
installation-cell launches retain same-cell provenance validation. This does
not change runtime selection, provision a missing owner, or adopt another
marketplace's runtime.

The Windows native install/update/provision entry joins the existing execution
owner before self-staging; an explicit cold caller uses that same finite driver,
not a second installation queue. Its source bootstrap requires Python 3.11+.
Completion retains the canonical runtime helpers and launcher inside the
immutable slot. Broker adoption then runs from the installed interpreter under
complete-slot retention, before selection, serving reconciliation or launch
callbacks. Reuse verifies the helper bytes without repairing a completed slot;
an adoption failure remains inside update rollback. The independent broker
retains its own generation references. Native uninstall removes the owned
registration under that same driver before deleting runtime files; pending
publication recovery refuses deletion, and dry-run never enters the driver.
Ordinary daemon launch still uses its
existing default, and never installs a broker as a spawn fallback. This source
integration does not establish full cold-construction, desktop or rollout
qualification.

Persistent Bridge service starts, command-triggered ensures and watchdog
replacements require an independently owned daemon lifetime. If the canonical
Windows durable launch refuses, they propagate that failure rather than retrying
inside the caller's cleanup Job. A failed watchdog launch records
`replacement-failed`, not `replacement-scheduled`, and the frontend keeps
serving: it may be merely slow, so the watchdog retries after a doubling wait
(capped at 300s) and resets that wait and its decline count after any healthy
probe. After four consecutive declines with no healthy probe, the frontend
hard-exits to release its singleton lock; nothing then serves until a later
ensure restarts it. Direct starts and passive generations
retain the same strict policy. Contained test mode remains deliberately
contained and does not qualify production caller-exit survival.

Source-qualified application startup resolves an unset installation-root override
from its installed physical slot. Before selection/publication it hydrates
session metadata without restart or open-turn mutations and registers HTTP
credential sources without reclaiming a predecessor's TCP relay listener.
Fresh startup may adopt that listener after publication; overlapping startup
waits for confirmed predecessor exit, then retries surviving Host attachment
and relay adoption. Each Host scan merges newly persisted predecessor metadata
without replacing successor-owned clients, locks, turns or subscribed event
streams. First startup creates the effective configuration directory before
acquiring its startup lock, including separate configuration roots.
Recoverable frontend detaches retain idle Hosts rather than authorizing
self-reaping; explicit stops and idle reapers keep their existing cleanup.
Heartbeat reconciliation, session GC and session reapers
remain fenced until startup settles and cold recovery is safe, so an overlapping
candidate cannot maintain the predecessor's live sessions. Cancellation retains native publication/wait workers
through completion, including event-loop teardown. Existing legacy startup
remains separate; this does not retrofit an older predecessor with the new
retirement behavior or prove every retained Host/consumer can reconnect.

Internal owner-driven deployment and service restart accept optional
`conditional`/`routing_dir` keyword arguments using the shared
[conditional cutover contract](../../libs/zdd/README.md#conditional-owner-operation-partial-lifecycle-support).
This bypasses caller configuration, legacy recovery and force-reaping, and
refuses legacy daemons without an authoritative effective-config snapshot.
Production capture/attestation is not yet wired; ordinary explicit cutover is
unchanged. Anonymous health and authenticated control remain distinct contracts.

A direct supervised start over a forwarded `active.json` row probes the
forward's `/health` under a short deadline first. A ready bridge skips the
local start (exit 0). An unanswered forward written within the grace window
exits 1 so `Restart=on-failure` retries. An older unanswered forward is moved
to `active.json.stale-forward` only after this process owns the daemon
singleton, and the local daemon then starts; if another daemon holds this or
any other port's daemon lease, the row is kept and the start exits 1. A daemon self-retires in
favor of a forward only when that forward answers `/health`.

An installer `update` reusing the selected completed slot separately checks the
daemon actually serving. Healthy/current serving is a no-op; a healthy, adopted
older daemon uses ordinary guarded cutover from the unchanged slot. The
installer-internal `deploy --reconcile-serving` mode retains the observed
PID/start reference, rechecks the predecessor at publication and authenticated
control, and confirms native exit without force-reaping. It requires the existing
control credential and never generates, repairs or rotates one. Missing, damaged,
unhealthy or changed ownership fails explicitly; an inactive installation or
forwarded route is not started locally. This mode neither repairs stale
cutovers nor substitutes for the effective-config conditional-repair contract.
A reconcile failure does not publish a success manifest or fall back to
stop/rebuild.

Guarded publication records the selected storage boundary with the route.
After a crash, that record and coherent durable retirement state can qualify
the original stores without a report from the outgoing process. A missing
or mismatched boundary is not repaired from the incoming configuration.
Only a proven local reservation can be replaced without naming a process
to signal. Central retirement still requires pinned native identities.
Conditional publication needs a store check from its captured runtime and
refuses before changing the route when that evidence is absent or retirement
is held. No ordinary CLI path supplies trusted capture evidence for a legacy
incumbent; it does not fall back to ambient configuration. A pinned central
signal can distinguish a fully paired hold owned by the routed successor in
a verified process domain; ambiguous or older custody still blocks the
signal. Recovery of a selected writer need not wait for unrelated cleanup.

Rollback validates the captured older predecessor rather than requiring the
target version and permits undrain only after that same native process is
verified at its restored route. A local-to-forwarded ownership change is a
refusal, not the initial forwarded-installation no-op. Native predecessor exit
is confirmed before the cutover lock and durable breadcrumb are released;
unresolved retirement or retained cutover evidence also blocks a later
healthy/current shortcut without attempting automatic recovery.
The installers first use `--reconcile-serving --probe-serving` read-only:
exit 0 means no transition, exit 10 identifies an older serving daemon, and
other exits fail. Only exit 10 acquires the existing reference-counted
`update-in-progress` marker around a freshly guarded reconcile, with cleanup
on success or failure. Current, inactive and forwarded no-ops remain marker-free.
Health observation and control probe the routed client address, including IPv6;
the captured predecessor's client never retries a connection into a replacement.
A previous-only route after graceful shutdown is inactive only when its native
process has verifiably exited or is absent and the route stays unchanged.
Permission failures, reused/live PIDs and retained cutover evidence still refuse
without repair. Supported bind addresses are checked against local OS binding,
not a literal-address list; native process and health ownership checks remain.
The successor CLI worker writes a fresh per-launch PID/native-birth receipt.
Reconcile retains that worker's native reference, separately from a broker or
virtual-environment launch handle, and matches its existing health slot PID,
slot ownership and birth before publication and retirement. A same-version
unrelated responder is not a successful launch. Cleanup uses identity-verified
graceful control, never a broker-PID tree kill; uncertain cleanup retains its
receipt and writer-reconciliation breadcrumb. Failure before drain admission
leaves the predecessor's raw route and any operator-owned drain unchanged.
Promotion and verify-before-retire reject a draining successor. Cleanup's
identity probe retains unready health payloads without weakening ordinary health
readiness checks. Watchdog replacement strips the one-shot launch ID rather than
replaying a receipt identity into a replacement process.
The passive serving worker also reads only the existing credential: a missing,
empty or malformed file after the parent's check fails without regeneration.
Ordinary daemon startup retains its create-capable credential loader.
Publication is recorded separately from the current route. Rollback must
non-forcingly drain a successor that may have accepted work before requesting
its shutdown, even if another owner has since replaced its route. A busy or
unverified successor is retained with reconciliation evidence; never-published
passive cleanup does not acquire a drain gate.
If published cleanup fails after closing an initially open admission gate,
it reopens only that gate, after fresh native-worker and exact active-publication
checks. Both the undrain acknowledgement and fresh health must confirm admission
is open. A pre-existing or unknown drain is not reopened, and changed ownership
refuses compensation. The original cleanup failure and reconciliation evidence
remain even when admission is successfully restored.
After draining a published successor, rollback revalidates the captured
predecessor's native identity and health before successor shutdown, and probes
again before restoring routing. Predecessor shutdown also requires its own
verified drain gate to remain closed. Confirmed clean guarded rollback clears its transient breadcrumb inside the
transaction so a fresh update can retry; uncertain cleanup or retirement
retains reconciliation evidence.

Read-only `deploy --reconcile-serving --probe-serving --probe-adoption --json`
reports `relaunch_selection`, `live_serving`, and `adoption` (`current`,
`deferred`, `inactive`, `forwarded`, or `unknown`) as distinct evidence without
starting, draining, or cutting over the daemon. An install that validly selects
an active incoming footprint for its registered launcher is not marked failed
solely because a verified predecessor still serves (`adoption.state = "deferred"`,
`install_valid = true`). On Windows `install-footprint=new`, the authoritative
registered launcher is `HKCU\...\Run\copilot-extensions-agent-bridge` invoking
`apps\agent-bridge\logon.ps1` (while a disabled legacy `\Agent Bridge` scheduled
task is intentionally superseded for rollback safety); run
`worktree-manager footprint convergence --inspect-windows-autostart --json` for
full Task Scheduler and canonical script verification.

Windows and WSL on one physical host are independent logical machines.
The shared machine owner projects a legacy Windows/WSL roster into `host`
and `host-wsl`, preserving their exact SSH profiles and physical association.
Bridge applies its missing SSH-alias default only after projection, using each
logical entry's own key. Explicit aliases (including an empty alias) are retained.
The bridge's topology loader consumes that projection; its raw parser retains
legacy parsing compatibility. Known-platform local detection selects a
projected legacy sibling, while explicitly declared execution spaces still
require their canonical `local_execution_space` selection. Physical grouping
is not transport, session or ownership identity.
The live-session extension obtains the machine key from Agent Worktrees.
A failed owner lookup remains incomplete and is retried with bounded backoff;
it never freezes a physical hostname as a guessed logical machine.
An incomplete lookup explicitly clears the registration's prior targeting
metadata atomically. Ordinary id-only heartbeats still retain metadata;
`clear_targeting_metadata: true` opts into session-only addressing until the
complete logical machine/project/worktree tuple is available again.
Exact registered session IDs retain lookup precedence, including legacy IDs
beginning with `live:`. Only a handle without an exact registered match is
interpreted as a qualified peer address; the prefix does not rename or reserve
previously accepted session IDs.
Explicit HTTP/client `qualified_peer: true` opts into tuple-only resolution
and the new protocol; qualified CLI forwarding supplies it. Prefix text alone
never upgrades a legacy exact-ID request to a newer carrier operation.
Qualified peer sends return their admission receipt without waiting by default.
Local represented sends may use `--wait` for finite model-facing consumption or
fresh pending-input evidence, independently of turn completion. Re-observe an
existing message with `delivery-receipt`; see
[delivery observations](docs/delegation-contract.md#model-facing-delivery-and-pending-input).
`--wait-reply` opts into receipt-backed post-consumption reply evidence, requiring
HTTP protocol 39 at both bridges and remote operation version 5. Qualified
addressing without a reply wait retains protocol-35/version-4 compatibility.

The opt-in `effective_runtime` module supplies the **configuration/manager**
capture component, not a complete `RuntimeSnapshot` adapter or an exposed
capture endpoint. It reads the serving app's current typed config, auth token,
actual database, manager policy overrides and explicitly declared required
environment. Startup-resolved roots and original port/relay policy must come from
the serving launch owner; missing origins refuse. Passive ports and deferred
relay activation do not overwrite durable policy. Captures remain immutable,
repr-redacted private bytes with opaque random identities; private comparisons
invalidate the binding when captured state changes, without publishing a hash
of credential values.

The represented manager is the legacy `SessionManager` only. A current Core V2
facade refuses this optional capture: its separate registry and actor state are
not represented by the existing snapshot. Private restoration explicitly
constructs the represented legacy manager without probing or creating a Core V2
registry, even when the recipient's ordinary-launch default enables Core V2.
Ordinary launch defaults and installer replacement remain unchanged.

Capture, private manager construction, writable adoption and candidate
attestation check the actual retained SQLite connection, not just `db_path`.
Its main-file name must match the advertised database, its query-only policy
must match the owner, and no uncaptured attached or temporary schema may exist.
Missing or closed connections refuse rather than being reopened. Prepared
file-identity checks remain separate; this is not native database-handle custody
or complete application adoption.

An explicit `include_resolver=True` expands coverage to the serving resolver's
current topology, agent credentials/configuration, exact local identity, applied
CLI namespaces, admission/cache state, and namespace/cold-store registry ledgers.
`resolver_runtime.restore_resolver` reconstructs that component without scanning
disk or executing providers. Failed provider replacements preserve the resolver
actually serving, not the newer scan candidate. Unknown resolver implementations,
opaque fallback callbacks and in-flight discovery/enumeration refuse capture.
An additional explicit `include_relay=True` captures known effective credential
sources, cached credentials and the composed `RelayTokenGate` owner. File-backed
gate paths retain their external store authority; capture does not read or freeze
those files. In-memory token registries remain private. `restore_relay` rebuilds
an **unstarted** server preserving any-match and scope-denial semantics without
minting credentials or re-running provider discovery. Opaque/legacy callbacks,
unknown or instance-modified sources, in-flight requests and unavailable relay
state refuse. Injected credential environment names must be explicitly declared
in the serving launch's required-environment contract.

`include_roster=True` additionally requires resolver and relay coverage and
captures the actual warmed `AgentRosterCache`, not merely the resolver's topology.
Unscanned discovery, uninitialized namespaces, in-flight scans, mismatched
provider identities and unknown cache implementations refuse. The detached
`roster_runtime.FrozenRoster` retains original same-execution-space monotonic
timestamps and only serves still-fresh observations. Failed/expired namespaces
remain incomplete; an explicit refresh request never pretends a scan occurred.
Restoration starts no cache task or provider process. Legacy component captures
remain supported for preparation but cannot grant foreground serving.

These expansions do not restore the complete application or constitute a full
`RuntimeSnapshot`.

`runtime_restore.restore_runtime` strictly prepares **complete component
coverage only** from an already authenticated private payload. It rejects
coercions, unknown/missing fields, partial coverage, config/manager disagreement
and undeclared environment. It restores the actual resolver and an unstarted
relay without disk discovery or credential minting. `build_manager` checks the
captured database and uses the existing construction owner while preserving the
session-host root and drain-only tunables. Required environment is returned as
a child-only mapping, including required-variable absence. Read-only manager
hydration preserves live statuses, open turns and replay events without startup
GC or synthesizing a predecessor-restart interruption. The child mapping binds
the captured config/install namespace and refuses conflicting declared root
environment. It never exports into the caller's process. Preparation is not
application readiness, native custody, routing publication or permission to
activate a listener.
`Database(path, read_only=True)` opens an existing, current-schema database using
SQLite read-only/query-only enforcement, without migration, directory creation
or an event-writer thread. It is suitable for passive hydration before adoption;
an absent or incompatible database refuses rather than provisioning itself.

`create_app(restored_runtime=...)` opts into a separate passive candidate
lifespan: read-only database hydration, the captured resolver and unstarted
relay, and **only** a nonsecret `/health` route. Candidate health reports
`status: candidate`, `ready: false` and a separate `candidate_ready` flag;
it is never active-serving readiness or native attestation. Config/token
overrides refuse. This path does not rediscover configuration, load telemetry
from disk/environment, publish routing or markers, start background ownership
loops, attach hosts or run the ordinary frontend's shutdown cleanup.
It leaves the predecessor's open turns, statuses and replay cursors intact.
The candidate records its actual executing interpreter separately from the
predecessor's captured executable; neither record is native process custody.
The ordinary launch owner's internal `_cmd_start` API accepts an explicit
`required_runtime_environment` tuple to record launch origins before working
directory and passive port/relay overrides. Omission keeps capture unconfigured;
an explicit empty tuple means no required variables, not ambient discovery.
There is no new CLI flag or automatic capture/repair activation.

`runtime_transfer` adds explicit private preparation and acknowledgement over an
already authenticated channel. The sender requires
[`OwnedChild`](../../libs/zdd/README.md#zddprivate_child----owned-child-birth-custody)
birth/principal/image custody matching the channel before transmitting state,
and privately rechecks capture freshness after the reply. The receiver requires
an independently established parent identity and opaque namespace before reading.
Its one-use receipt checks actual passive readiness, read-only database, current
executable and config/install roots, plus exact config/manager/resolver/relay,
auth and declared environment state. Reply fields and JSON types must match
exactly. One original `Deadline` covers transfer and acknowledgement; an
unacknowledged candidate is not successful preparation.

Before acknowledgement, `PendingRuntime.bind_predecessor(app, endpoint)` can
explicitly retain the authenticated channel's original native peer reference.
The expected full published endpoint is supplied independently of frames and
must match the registered parent's birth/principal, differ from the candidate,
and remain the exact active publication under the routing fence. The same
original preparation deadline covers acquisition and acknowledgement; unknown
channels, foreign identities, stale publications and late binding refuse.
Acknowledgement rechecks the live publication and consumes failures without
retry. Failed acquisition/acknowledgement releases retained custody; successful
custody belongs to the candidate lifespan and is closed even if database
cleanup fails. It is separate from `OwnedChild` signalling custody.

`require_predecessor_exit(endpoint, deadline)` checks the same full endpoint
and captured configuration identity against the **retained native reference**,
using a later receiver's original budget. Closing the preparation channel,
reaping the process, a coordinator claim, a missing PID or an HTTP response
cannot substitute for exact native exit. This nonblocking requirement is
evidence only, not an `ADOPT` grant. `test_predecessor_runtime.py` covers binding,
refusal and cleanup policy; the native transfer matrix also proves live-peer
refusal after channel closure on Linux and Windows.

This is a component API, not a production launcher or listener. It does not
export into the sender environment, grant active-serving readiness, publish a
route or authorize adoption, drain or retirement. `test_runtime_transfer.py`
contains bounded native Linux/Windows child-transfer, continuity, drift and
receipt-refusal proofs; `-k 'runtime_transfer and not real'` is the focused
protocol smoke selection, while the unfiltered file is the explicit native
matrix. Use the bounded paths in [`TESTING.md`](../../TESTING.md).
Restricted launch inheritance and persistent child lifetime, post-exit adoption,
and full cutover/exit acceptance remain required before automatic
retirement. No automatic registration, runtime update or repair enablement is
added by constructing these components.

`runtime_controls.RuntimeControls` explicitly binds the application event loop,
actual retained listening socket, current process birth and effective private
configuration to the shared receiver's native peer and exact-publication grants.
Serving applications support private capture, attestation, synchronous
drain/undrain and **graceful shutdown intent**, not proof of exit. Drain gates do
not schedule work or arm an unfenced auto-undrain watchdog; an outstanding
ordinary drain/watchdog refuses this path, and ordinary controls cannot release
a private drain. Each later mutation requires a fresh one-use grant and routing
fence. Ordinary-mode drain watchdog behavior is otherwise unchanged.

A privately prepared candidate supports route-lock-free attestation with
`ready: false`, plus distinct `ATTEST_PREPARED` evidence with `prepared: true`;
it must have completely written its receipt and still match its
actual prepared resources and immutable private state. Receipt write failures
remain consumed but do not mark it prepared. `ACTIVATE_RESOURCES` is a separate
one-use grant requiring the candidate's exact active publication. It replaces
the passive database owner with a writable connection to the same existing,
current-schema WAL database, without migration, directory creation, SQLite busy waits
or an event-writer thread. The app, manager and pinned hydrated event logs adopt
the same owner without altering existing event IDs, open turns or replay cursors; both old
and new owners close outside the fence at candidate shutdown. File replacement,
schema/journal mismatch and repeated activation refuse. Immutable configuration
and exact resource-owner checks remain enforced after this resource transition.
The original grant deadline and immutable configuration are rechecked after
opening, before swapping ownership; expiry, cancellation or drift closes the
unadopted resource and leaves the passive owner unchanged.
The candidate remains health-only, passive and `ready: false`; writable
resources are not serving readiness.

After resource adoption, `PendingRuntime.prepare_serving` explicitly prepares
the ordinary authenticated ASGI graph from the captured config/token and actual
restored manager/resolver, and starts an initially idle event writer **outside**
the routing fence. Preparation exposes no serving routes and does not set
readiness. Failed preparation retains cleanup ownership and cannot be retried or
committed by a later grant. It does not run the ordinary lifespan, rediscover
configuration/topology, start maintenance or roster-refresh loops, attach hosts,
bind the singleton relay or publish markers.

The separate `ACTIVATE_SERVING` grant requires the candidate to be the exact
active publication. Its short synchronous commit verifies the retained listening
socket, actual started server, healthy writable database/event writer, warmed
captured roster, immutable effective state and authenticated middleware/route
graph. It then exposes foreground routes and attests `ready: true`.
`adopted: false` remains explicit: foreground serving is not post-exit singleton,
host or maintenance adoption. No candidate can capture, drain, undrain or retire
through this component. `ADOPT` remains unavailable until those resources have
their own receiver-fenced lifecycle. Candidate shutdown retracts the local
dispatch target and closes both database owners outside the routing fence.

An explicitly supplied predecessor endpoint enables the candidate's separate
`RESERVE_SINGLETON` and `ACTIVATE_SINGLETON` relay capabilities. Reservation
requires foreground activation, the captured relay graph and exact exit through
the previously retained predecessor reference. It binds **only the captured
loopback port**, without ordinary startup, port eviction, credential minting or
an ephemeral fallback. Windows uses exclusive-address ownership; Unix permits
normal departed-connection TIME_WAIT reuse, but never simultaneous listeners
or `SO_REUSEPORT`.

`PendingRuntime.prepare_relay(app)` prepares the async transport **outside**
the routing fence, within the original reservation deadline. Its accept-time
gate closes pre-commit connections without entering credential handlers.
A fresh `ACTIVATE_SINGLETON` grant rechecks native peer, exact active
publication, predecessor exit, effective state and retained transport before
opening admission. It returns `relay_ready: true, adopted: false`; neither
reservation nor transport preparation grants credential access. Replay,
expired reservation, drift and occupied ports refuse. Candidate shutdown
closes only its own reservation, transport and client tasks, with bounded
async cleanup outside the fence; a foreign relay owner is never stopped.
`test_staged_relay.py` and `test_relay_adoption.py` cover these policies.
`test_relay_adoption_native.py` uses three real processes on Linux and Windows
to prove live-predecessor refusal, exact exit after preparation-channel closure,
same-port reservation, closed admission, fresh native activation, restored
credential-source/token-gate behavior and owned cleanup.

These components do not install a production private-control listener, attach
hosts, publish a route, cancel turns or replace native exit evidence with a
claim. `test_runtime_controls.py` includes
native Linux/Windows private-channel capture, passive readiness and preparation
attestation proofs;
`-k 'runtime_controls and not real'` is its focused protocol smoke selection.

The explicit hosted connection readback checks a newly owned private Unix data forward
against the original generated SSH profile, authenticated Host incarnation,
attachment epoch and ACK cursor. A Host that does not opt into attachment
evidence remains unsupported for readback; existing v2 launches and callers
are unchanged. It confirms the same in-process ACP callback is still waiting
on the original streams before returning to that owner. It never replaces
the incumbent forward, answers or replays a callback, or publishes hosted
waiters through the ordinary observation API. This is data-route readback,
not independent far-side frontend placement evidence or production handback.
This mechanism is qualified in isolated fixtures with explicit evidence
opt-ins. The shipped Bridge launch and attachment paths do not enable or
request that evidence or invoke the verifier.
Readback never acquires or closes a custom TCP forward. If session deletion is
refused, readback can resume once the prior probes finish draining and the same
venue still owns the session. A `core_v2` end must prove complete registration
discovery before treating an empty listing as Host absence; a peer without
that read-only capability cannot qualify the end. An idle end does not
reattach a live Host to create an ACP observer. Before stop
admission a retry can continue only against the original launch and lineage.
The assignment is held before the terminate handshake. A cutoff before proof
leaves the unsent attempt retryable and queued work untouched. A confirmed stop
or verified absence permits local queue cleanup only after its receipt records
the stop or absence-only teardown. After an unconfirmed dispatch,
a retry checks absence and settles cleanup without sending another stop. A
retained current Host claim or hint cannot prove absence from PID
death alone. A retry cannot inherit a replacement. Regular and native exact
end recheck strict registration absence after retained-forward cleanup, then
fence the V2 record durably before releasing the assignment in the legacy
deletion transaction. If that commit succeeds but V2 removal does not, restart
completes the V2 retirement without reattaching or stopping a Host.
One durable preparation owner can record or withdraw a stop witness. The
Linux exact-stop SSH guardian waits for its process-scope evidence to commit
before executing SSH. An unsent receipt does not release placement while the
forward may still exist.
Startup clears abandoned preparation only after proving the preparer process
is gone and any recorded forward scope has settled; recovery sends no stop.
Startup and heartbeat passive attachment take the same per-session admission
lease against stop preparation. Heartbeat checks due sessions in one batch;
each attach still requires a current, unheld launch. Retained SSH and
SSH-backed container rows can use this read path without Linux stop authority.
Startup reconciles pending turn receipts under the lease and the turn lock.
Final retirement joins outstanding mesh commands before deletion, and a
failed deletion leaves the original proof path available to a retry.
Non-forced exact end requires a live, bound ACP connection before stopping a
registered Host, including an ordinary DELETE without a caller key. A proven
absent Host can still be reconciled without a connection. Final database
deletion runs off the serving loop: the target's event queue and writer
admission share the remaining deadline, idle retirement rechecks subscribers
at admission, and an admitted commit retains its fences through cancellation.
Registry retirement uses a separate WAL connection so read routes can still
serve committed state while the registry write is in flight. Unrelated turn
outcomes settle after that writer releases without dropping the result or
blocking the serving loop. If Core stays busy through shutdown, the legacy
turn store retains an incarnation-bound outcome for restart reconciliation.
New prompts can retry while the writer is occupied; existing keys can still
be replayed or rejected as conflicts without waiting for a write.
A retired route retains its original storage proof outside the client
fallback slots. It cannot supply an HTTP or stream endpoint.
While retirement is unresolved, ordinary selection may move to a successor
that opened the verified shared stores, leaving the receipt and assignment
held. An unresolved legacy/Core deletion split still blocks demotion of its
live writer; a confirmed exit permits recovery against the verified stores.
A previous reader cannot rebuild the held venue or move its assignment.
Normal startup, Source startup, and ordinary installer deployment check the
shared assignment store and preparation ledger before publishing over a live
predecessor. The incoming writer must prove it opened the verified stores
even when no retirement is pending. A demoted writer cannot begin or advance
exact retirement. Legacy deletion can release a retained assignment only after
exact retirement preparation in that transaction. The durable Core fence
makes a retry safe if the writer exits before finalizing Core. Central fallback
repeats the check at the identity-pinned signal without holding the writer
lease while waiting for exit. Confirmed predecessor exit remains eligible
for durable recovery.
Startup can defer a slow retirement check without unlocking its worker or
allowing a retry to race the assignment hold. Remote recovery can revalidate
the previously verified observer recorded in the fence after a bundle upgrade;
it never stages an observer during strict discovery.
Same-key retries, ordinary DELETE retries, native exact-end retries and
zero-turn sweeps reconcile an attempted stop through read-only absence checks
even when restart marked the session for reattachment. Switching caller keys
or end routes cannot bypass an unresolved stop witness. Automatic retries back
off when a Host claim cannot be cleared. Native idle end keeps the assignment
if a subscriber arrives during final cleanup. Linux SSH stop forwards are
caller-owned; recovery verifies that their recorded local process scope is
gone before releasing placement after a crash.
New mesh SSH and SSH-backed container sessions use the legacy manager on
non-Linux bridges, where exact stop cannot retain the original forward scope.
Retained V2 rows may still be read; exact retirement preserves the assignment
if it cannot prove the original venue or Host identity. Do not bind a current
alias to an old row or infer a known launch's absence from an empty directory
without original process evidence. New owned launches retain their process
birth at first successful authentication, including on reattach. The proof
supports read-only absence checks without a control address. Older records
are not backfilled.

The shared [two-phase conditional contract](../../libs/zdd/README.md#conditional-owner-operation-partial-lifecycle-support)
can now separate passive preparation from foreground activation.
`test_runtime_serving.py` exercises native Linux/Windows private grants with an
actual uvicorn listener and authenticated HTTP, including warmed-roster
completeness, replay/drift refusal, and event/turn/cursor continuity. The ordinary
launch path remains unchanged. Full post-exit host/cache/maintenance adoption,
bounded ownership-aware frontend shutdown, the production restricted launcher
and complete `RuntimeSnapshot` wiring remain unimplemented on this private path.
The current component still strictly checks captured source/cache state;
ongoing mutable-cache/token lifecycle authority is part of that remaining full
adapter, not established by initial singleton activation. Native foreground
and singleton proofs are component evidence, not full cutover or
production-lifetime acceptance; automatic activation remains disabled.

On Linux, `serve_continuity_read` binds a private Unix listener for one
owner-selected native peer, session and message receipt. The request cannot
select another session or invoke lifecycle controls. On the owning app loop
it records the exact routed receiver, original session/durable ID and receipt
stage, and actual local ACP callback occurrence identities. Receipt lookup
uses a separate read-only SQLite connection without a lock wait, off the app
loop. The owning loop rechecks identity, route, and callbacks before replying;
an expired read or changed evidence cannot return success. Partial or unknown
callback state, including unsupported SSH/host transports, refuses rather than
returning an empty continuity proof. Cancellation closes only the bound socket;
the read does not answer callbacks or access credentials. This is observation
of one owner, not a transfer receipt or a writer or rollback authorization.

[Native Session Host attachment](docs/private-host-attachment.md) describes the
separate opt-in host-owned capture, original-frontend exit custody, fixed-size
TCP staging ticket and freshly granted cursor-preserving activation component.
It is proved with real Linux/Windows frontend and child processes, but is not
wired into production host launch or the main runtime snapshot/ADOPT adapter.
Legacy hosts cannot acquire this authority by reloading their index.

[Session preference authority](docs/session-preferences.md) documents optional
execution-user defaults, the unchanged caller-settings default, and the
execution/ACP capability limits.

## Responsibility boundary

The [projection acceptance examples](docs/plugin-projection-examples.md) map
controller declarations and execution locations to target-local settings and
ACP directory arguments, including source preservation, repository scoping and
target-owned relocation. They distinguish the required outputs from adapters
whose integration remains open in the active effort.

The [host/child projection atlas](docs/plugin-projection-atlas.html) adds an
offline relationship matrix and diagrams. In particular, a same-repository
child worktree uses its own target-native local marketplace, not its parent's
or the repository anchor's revision.

Ordinary static local ACP targets prepare plugins after real Worktrees
allocation (or an explicit existing cwd), before either the raw child or local
Session Host starts. Related selection and payload declarations prefer the
verified controller worktree over configured anchors. Target-native settings
retain authority. Already-local payloads are direct filesystem references:
preparation never snapshots them or writes catalogs into source marketplaces.
Selected remote sources use the shared verified, checkout-isolated installer
before the atomic repository-local registration barrier.

ACP gets every effective prepared directory. Structured resolver provenance
replaces only automatic plugin arguments; configured and request arguments
remain verbatim, and prepared argv is not persisted onto the target. Gitless
legacy directories have no registration surface and retain their old launch.
The final child environment also selects the native installer and accompanies
Git/installer subprocesses, without modifying daemon globals. An explicit
`copilot_path` wins over environment discovery for a direct local launch's
installer, matching that launch's executable precedence. Cancellation waits
for bounded in-flight preparation to quiesce before propagating.

For managed Worktrees launches, the merged target and resolved plan environment
selects the **packaging CLI** through `COPILOT_PATH` or `PATH`, as in the shared
remote preparation engine. It is independent of an opaque runtime/setup wrapper:
Bridge never invokes that wrapper's argv as the plugin installer and does not
assert installer/runtime binary identity. Installation verifies the selected
payloads and registration before returning the unchanged runtime command.
An unavailable or invalid packaging CLI fails when installation requires it;
direct-reference-only preparation does not invoke it. This contract adds no
Worktrees launch-plan metadata or configuration.

Ordinary local CLI acquisition is integrated through the existing Worktrees
owner after its profile-environment merge and before mux creation. Bridge-owned
task delivery requires protocol 44 and confirmation of the compiled native
plugin selection; live reuse requires preparation evidence bound to that same
native session. See the [startup-readiness contract](docs/startup-plugin-readiness.md).
Ordinary operator launches are not retrofitted with this task gate.
This capability floor does not raise the minimum-supported protocol or narrow
the compatibility range of existing operations.

Ordinary static SSH ACP targets use the same controller-selection and native
target-precedence rules. The existing SSH owner first resolves the real remote
worktree, including when a stored target already carries an id and cwd, then
streams the shared stdlib preparation engine to the receiver's Python 3.10+.
Local controller payloads are reflected into that execution world; Git sources
retain their declarations. The receiver registers the complete effective set
before Bridge opens productive ACP stdio, passing every effective directory
without replacing explicit configuration/request flags. The existing project
binstub, account/profile, authentication hooks and launch environment remain
the launch authority. Explicit Gitless directories retain their legacy behavior.

Preparation payloads travel on stdin, not SSH argv. POSIX uses `python3`;
Windows uses a short encoded PowerShell command and a hidden Python process
with both output pipes drained concurrently. The streamed receiver bounds its
worker to 540 seconds and contains installer descendants in a POSIX process
group or a Windows kill-on-close Job. A POSIX keeper retains group ownership
until cleanup on success, error or timeout; its own bounded fallback also
handles a lost supervisor. Windows starts an independent worker-owned Job
deadline before executing preparation, so losing the supervisor does not
remove the deadline. Cancellation waits for the bounded
channel to settle before propagating: killing a local SSH client alone does not
prove that the remote writer stopped. A failed or cancelled preparation never
opens productive ACP stdio. This is ACP preparation integration, not proof of
native skill acceptance or of a deployed/running release.

Supported headed SSH CLI dispatch uses the existing
[`agent-ssh copilot` owner](../agent-ssh/README.md), not the static ACP launcher.
Bridge queries its actual repository, forwards current-controller selections
and roots, and fences the selected repository. Attached and detached modes
prepare settings before native launch and use the existing Bridge-owned
untyped-seed readiness gate; attached mode then joins that same mux.
Unknown admission retains a durable delivery journal and the original native
session instead of launching a replacement. Source controls are distinct
from live cross-machine skill proof and authorized installed rollout.

The receiver verifies the Git repository root separately from the productive
execution directory. Registration and its raw compiled context belong to that
root; the launch retains the resolved execution cwd, including nested
directories. Prepared launch metadata carries both identities rather than
requiring an execution subdirectory to equal the repository root.
The probe removes the same inherited Git selectors as the shared engine and
uses its canonical execution lookup. Git queries and target-ownership discovery
resolve the native binary through the execution environment, including Windows
quoted/relative PATH entries, rather than falling back to a daemon's toolchain.

Remaining exclusions are command wrappers, privileged
configurations (including POSIX `requires_admin`), sub-daemon relays and
receiver-local Session Host runners. Their existing launch behavior remains
unchanged. Host-backed loopback preparation additionally
checks the configured effective SSH login against the current login, retaining
the actual SSH target's environment-user-before-agent-user precedence. An unset
login may resolve through SSH alias configuration; neither it nor a different
explicit account proves ordinary local preparation. Login comparison remains
exact, without introducing account-name normalization. Platform/machine routing
is unchanged.

Trusted-venue plugin preparation uses the dispatcher's controller worktree,
not the daemon's launch directory or the remote product checkout when controller
context is supplied. A declared `caller_owner_ref` resolves through the
Worktrees owner to its local, nonterminal checkout; any supplied controller
path must agree, and a `#session` qualifier must match `caller_session_id`.
When the selected Worktrees owner supplies version-1 `reporting_context`, its
current execution identity is authoritative, outside the durable rows.
Machine-free rows and stale or malformed row labels cannot override that
reporter. A renamed reporter is consumed on the next query without rewriting
the row or adding another lookup. Invalid or unavailable current context
refuses verification; it never falls back to matching row labels or the
Bridge daemon's hostname.
For older providers omitting reporting context, explicit version-1 rows are
decoded by the shared dependency-free
identity codec: the owner reference must match the separate execution owner,
not the physical host shared by native and guest environments. Physical and
environment metadata remains unchanged. Malformed explicit tuples refuse
before plugin-provider or transport effects. Unversioned physical-machine rows
with an explicit platform also match the equivalent qualified execution label
through the shared machine/environment compatibility codec. For example,
`machine: example-host` with `platform: wsl` matches `example-host-wsl`, not
the native `example-host-win` execution. Missing platform metadata does not
prove that equivalence, and an explicit versioned execution owner is never
replaced by this legacy interpretation. Standalone snapshots embed the codec and
do not require a sibling Worktrees runtime.
Without declared ownership, an absolute existing `caller_worktree` directory
is accepted without Worktrees adoption. With neither, legacy configured
provider discovery remains unchanged; opaque affinity IDs are not paths.
Invalid explicit controller context refuses launch rather than falling back.
These rules also apply to replacement on recovery. Selection uses only a
per-subprocess cwd, never daemon `chdir`, adoption changes, or global profiles.

Related-repository selections retain their `enable` boolean through provider
metadata, replacement preparation and both launch modes. Provider CLI handoffs
use `--stage-plugin SOURCE` for enabled selections and
`--stage-plugin-disabled SOURCE` for disabled selections, without changing source
strings. Legacy retained plain-source rows still mean enabled. If a related
payload also appears in the provider plan, its current payload details can
replace stale details without replacing the provider's enablement decision.
When that related lookup is deferred, the provider's resolved origin or archive
is retained rather than replaced with an unresolved target-side lookup.
Native CLI dispatch resolves the caller's repository root from nested working
directories and searches it before configured anchors for both related selections
and reflected payloads, even when that checkout has no venue-provider config.
Container, SSH and local Dev Box preparation (including container and SSH CLI
mode) read related selections from the
Worktrees owner's layered `agent-worktrees related list --json --repo <root>`
view for each searched root, in order. That view applies the owner's precedence
across plugin-contributed, canonical, harness, machine and knowledge layers.
The first root whose view has a matching entry decides the selection, and an
empty selection there is authoritative. A layered selection replaces the
committed-file selections recorded in the hosting metadata. A root whose owner is unavailable,
refuses, times out or omits `plugins` falls back to that root's committed
`.agent-worktrees/related.yaml`. CodeSpace plans read the committed files
directly.

The existing Bridge-owned request provenance records whether controller
context was explicit or inherited from affinity. An inherited ID remains
opaque even when it looks absolute: only an actually usable absolute directory
provides cwd; otherwise configured discovery continues without changing the
claim identity. Known explicit context never downgrades during recovery or
provider refresh. For older unmarked records only, a `caller_worktree` equal to
the session's `caller_id`, without a declared owner, retains the legacy affinity
interpretation. Ignoring an unavailable absolute-looking legacy directory emits
a warning without the raw path; nonmatching explicit context still validates.

Before plugin preparation, a cold credential reverse-forward uses the existing
Session Host startup readiness budget. It must complete a real relay-protocol
round trip before installation or child launch; the short post-launch relay
health deadline does not bound initial SSH establishment.

Fresh and replacement launches resolve leading literal or environment-selected
`cd` overrides before trusting conventional workspace metadata. Preparation,
the child command, and ACP use the same concrete directory; live reattachment
continues using its persisted workspace.

Pre-launch cancellation releases only that start's resources. Once a launch
request is submitted, cancellation requires remote cleanup checked against the
session, launch nonce, boot identity, and PID start times before ownership can
be released. Missing or mismatched launch authority is inconclusive, so claims
and TargetLocks remain held rather than permitting a duplicate child.
Claim admission records an explicit `skipped` outcome when no claim was
attempted (no owner, disabled admission, or absent management command). A
pre-launch failure then releases only the new local lock, without inferring
claim ownership from a later PATH lookup. Acquired or uncertain attempted
claims still require confirmed release.
Admission also snapshots the exact Codespace name and claim owner into existing
session-owned target metadata, independently of controller provenance. Normal
teardown and daemon-restart cleanup use that durable identity; known skipped
admission has no claim to release, while legacy unmarked targets retain their
caller-worktree fallback.
Fresh attempts record no claim before target-lock admission, so a refused alias
cannot inherit legacy teardown authority over an incumbent's same-owner claim.
Confirmed rollback commits an explicit no-claim receipt before releasing the
new local lock, so ending an older failed session cannot release a later
same-owner lease. Unconfirmed release and inherited/transferred obligations
retain their recorded identity.

agent-bridge owns **live cross-boundary agent communication**: starting or
resuming a persistent session, sending a turn, streaming its response, and
steering or taking over that live agent across repository, worktree, machine,
or venue boundaries. It does not own generic delegation policy or durable task
state. Native Task sub-agents serve in-session assignments; agent-bridge serves
live cross-boundary conversations. `agent-dispatch:agent-dispatch` owns queued
tasks, atomic claims, retries and supervision. These capability distinctions
do not prescribe whether arbitrary work should be delegated.

The current session-oriented controls and the target compact delegation
semantics are mapped in
[Delegated-agent contract](docs/delegation-contract.md). That baseline defines
logical identity, caller relationships, attention reasons, and message
idempotency without changing the existing CLI, HTTP/SSE, ACP, or Session Host
contracts.

Agent-facing sessions receive an exact payload-local command through the
session command catalog. That command resolves and, when necessary, provisions
the runtime from its own payload without searching `PATH` for another
marketplace's same-named plugin. On Windows the catalog publishes the direct
`.ps1` entry. PowerShell-aware callers use that entry; native process callers
invoke it through their PowerShell host's script boundary. PowerShell 7 accepts
`-File`; Windows PowerShell 5.1 rejects a standalone `-` in that host argument
list, so native callers submitting `--prompt-file -` use a safely quoted
`-Command`/`-EncodedCommand` invocation instead. Prompt bytes still travel only
through stdin. The `.cmd` entry
remains for CMD-compatible callers, including the remote carrier command.
Both paths retain normal runtime selection and admission. Native stdin is
inherited as bytes, including framed carrier traffic and quoted, multiline
`--prompt-file -` bodies; an actual PowerShell object pipeline remains text
input rather than a binary transport.

Cold legacy first use checks the selected installation's runtime-deployment
policy before acquisition, queue or plugin writes, then submits the fixed
`provision` action through its packaged installation driver and synchronously
observes that caller-independent owner. It owns no outer provisioning lock or
private provision-status writer. The `::agent-provisioning::` stderr cue points
to driver-owned progress; it is not readiness or a completion estimate.
Healthy managed runtimes remain callable read-only without publication permission
or a new request. Pinned/nested calls, cold cells/custom roots and missing or
older dispatch/admission/driver support refuse rather than falling back to a
direct installer.

Generated global wrappers retain the exact publisher or their source-qualified
selected snapshot; unreceipted Windows copies require their exact publisher
for cold execution. If that source is unavailable, only a healthy legacy runtime
may run through its qualified deployed resolver. A requested installation context
never falls back to that legacy runtime. Both primary wrappers clear ambient
`PYTHONPATH`/`PYTHONHOME` before resolver-only fallback, matching the payload gate.
Explicit installers and bootstrap have
their own action contracts; command adoption does not change their service
options or enroll maintenance.

The legacy global wrappers remain explicit compatibility and management
boundaries for callers that do not inherit session catalogs: daemon and service
launchers, picker pivots, remote commands, provider manifests and provider
process boundaries, elevated launchers, and out-of-session management callers.
Catalog adoption does not make those callers payload-aware; they retain their
current commands until an attributable launcher contract reaches each surface.

### Worktree-picker "Bridges" pivot

The installer drops a pivot manifest at `~/.agent-worktrees/pivots/
agent-bridge.json` so the agent-worktrees Textual picker grows a **Bridges**
pivot, rendering the registered-agent roster through `agent-bridge --json
agents`. The manifest declares `"stream": true, "subscribe": true`
(pivot-streaming-transport Phase 2): the Picker runs `agents --stream`
instead of a plain one-shot call, consuming a line-delimited NDJSON envelope
(`begin`/`row`/`done`) so the roster paints progressively, then holds that
channel open -- every 45 seconds (`--interval`, matching the Picker's prior
one-shot repoll cadence) the roster is re-fetched
in-process and diffed against the last snapshot, emitting `delta`/`removed`
frames keyed by agent `name` so an open pivot updates live without
re-invoking the CLI per refresh. Falls back automatically to the plain
one-shot JSON call on an older `agent-bridge` that doesn't understand
`--stream`; a held channel that drops mid-session reconnects with bounded
backoff rather than freezing (the Picker-owned `subscribe` EOF/reconnect
contract -- see `worktree-manager`'s `tasks.py`). A topology-profile error on
the initial fetch surfaces as a stream `error` frame (same contract as a
bridge-connection failure) rather than being silently dropped.

## How It Works

Agent Bridge runs as a local HTTP service on an OS-assigned loopback port by
default. The daemon advertises its live endpoint in `~/.agent-bridge/active.json`
and the CLI discovers it there, so callers should use `agent-bridge status`
rather than hardcoding a port. Multiple Copilot CLI sessions can start, stop,
resume, and observe conversations with agents running locally, over SSH, or via
optional namespace providers such as `codespace:` and `container:`.

agent-bridge is a **standalone persistent daemon** -- enabling only this plugin
is enough for its core service, static/local agents, WebSocket ACP surface, and
live-session registry. Sibling plugins compose opportunistically: when a sibling
drops a provider manifest into `~/.agent-bridge/providers.d/`, its namespace
(for example `codespace:` or `container:`) appears; when it also exposes a
credential-relay profile, agent-bridge folds those sources into its relay. If a
sibling is absent, only that sibling's namespace/relay feature is absent.
Provider discovery is desired-set based: deleting, invalidating, or losing the
command target of a manifest withdraws that dynamic namespace without a daemon
restart. Bad entries warn but do not block valid peers. `agent-bridge doctor`
lists every provider finding with the exact entry, target, and cleanup or
re-registration remedy.

An exact ready provider-exec instance can opt into replay-safe native creation
with `create <agent> --creation-key <key> --provider-instance` (HTTP protocol
36). It retains one native result without allocating or fabricating a worktree.
Ordinary keyed creation remains local-worktree-only. See
[session creation contracts](docs/session-acquisition.md#exact-provider-instance-creation)
for pending/terminal recovery and the separate first-prompt boundary.

New owned SSH workspaces use the
[origin-owned Worktrees allocation consumer](docs/owned-workspace-allocation.md)
before resolving the existing child. This does not enable keyed remote
embodiment or relocate a foreign caller's origin ledger.

### Namespace reader observations

On POSIX, a `namespace-list` read whose provider command is a payload runtime
gate declaring the [launch-plan contract](../../docs/patterns/uniform-runtime-resolution.md#admitted-launch-plans)
replays that gate's admitted final launch instead of re-running the gate's
installation-context, slot-selection and uv admission chain on every poll.
Replay starts after two consecutive gate passes report the same plan while a
fingerprint of every admission input is unchanged (the reported
installation-context checks re-evaluated in process, gate files, runtime-slot
markers, interpreter, uv and the bridge environment). Any difference, error or
unreadable input sends the read back through the gate; a changed input that
leaves the plan unchanged costs one gate pass. A planning call's own gate pass
runs unobserved, so CPU observations, when enabled, cover only the observed
launch. Replayed reads emit no gate boot-trace records. Windows and
non-payload commands always use the gate.

Namespace reader CPU observation is an opt-in diagnostic. It is off by default
because each sampled read walks the host process table; set
`AGENT_BRIDGE_READER_CPU_OBSERVATION=1` (`true`/`yes`/`on` also accepted) in
the bridge daemon's environment to enable it. When disabled, `namespace-list`
reads keep the same owned-command timeout and kill semantics but start no
sampler thread and emit neither event below. The rest of this section
describes the enabled behavior.

Only CLI `namespace-list` reads use optional procutil CPU metrics. Agent Bridge
opts into the metrics backend; other procutil consumers remain stdlib-only.
Each native read captures its owned PID and creation identity before waiting or
reaping. Sampling is provider-local, off-loop, at most once per second, with a
100ms best-effort join. A pending native sample prevents overlapping sampling
on later reads, independently of command completion or caller cancellation.
The roster cache retains those exact futures across provider replacement and
bounded shutdown.

The existing configured telemetry sink receives `reader_cpu_observation`
events: plugin, `namespace-list` role, bounded namespace key, root PID/creation
time, native wall duration, `observed_cpu_seconds`, `coverage`, `truncated` and
bounded PID/reason `issues`. No arguments, output or paths are emitted.
CPU values are observed lower bounds, not exhaustive tree totals. Unavailable,
failed or rate-limited measurements retain an earlier valid lower bound when
one exists; otherwise they remain `null`. Uncertainty is always explicit.
Wall duration remains `null` until the native command finishes; a cancelled
asyncio task does not establish thread/process completion.
Each event's `sample` is the bounded current native accounting record;
`observation_sample` identifies the successful sample that supplied the CPU
lower bound, which may precede a failed or pending attempt. The separate
`reader_cpu_sample_completed` event exports final accounting even after the
command or its waiter ends. It includes only the same role/namespace/root
identity and sample record, never backend exception text. Collector wall and
thread CPU costs remain separate from command wall duration and tree CPU.
Deduplicate accounting by `(instance, sequence)`, including cached reuse or a
record repeated in both event types. See
[`agent-procutil` accounting](../../libs/agent-procutil/README.md#optional-owned-process-cpu-observations)
for clock uncertainty and the pending/completion contract.

Both event types also carry an immutable `collector` snapshot for the
`(plugin, role, namespace)` measurement key. Its anonymous `epoch` lasts for
one provider observation scope; replacing/recreating that scope starts a
distinct epoch, while old native callbacks continue updating only their old
epoch. Epochs are not owner-session identities or slot-release authority.
`completed`, `succeeded` and `failed` count actual finished sampling attempts,
not cached reuse, command completion or cancelled waits. Completion callbacks
retain a bounded per-sampler cursor; the ledger retains no sampler/event history.
`wall_seconds` and `thread_cpu_seconds` are independent collector-cost lower
bounds. Their `wall_known`/`wall_unknown` and
`thread_cpu_known`/`thread_cpu_unknown` counts distinguish known zero from
missing cost; a total with no known contribution is `null`.
Failed attempts may contribute known cost. These totals never include command
wall time or process-tree CPU and must not be summed again across snapshots.
Unknown contributions and bounded `issues` make incompleteness explicit.
Sequence gaps/invalid provenance report lost continuity; count overflow freezes
the bounded counters without wrapping, and cost overflow preserves the previous
lower bound with an unknown contribution. None silently starts a fresh epoch.

Measurement failure does not discard valid enumeration. Resolve, ensure-ready
and target-repo calls are not instrumented. No CPU admission policy, process
registry or new termination behavior is implied; existing execution deadlines
and fallback/completeness semantics remain unchanged.

## Streaming & the delivery cursor

When a host agent delegates work with `send`, it gets a **continuous, low-noise
feed** of the remote agent's progress -- not a silent block that looks "stuck".

- **`send`** streams bridge-owned ACP turns by default. Represented live-session
  sends return an inbox receipt immediately; see
  [peer messaging](skills/agent-bridge/references/agent-messages.md) for bounded
  readback and optional reply waiting.
- **`wait`** streams the in-flight turn to completion.
- **`read`** resumes an ACP feed or does random-access historical reads.
  Represented live sessions return a bounded cursor-neutral result snapshot,
  including pending inbox metadata and an optional message receipt.
- **`start`** does not stream (no conversation yet).

### Collapsed feed (default)

To avoid polluting the host agent's context, the feed is **collapsed**:

- **agent messages** stream in full (the signal);
- **chain-of-thought** collapses to a single `▸ thinking…` marker per burst;
- **tool calls** collapse to one line: `▸ running: <title> … done`.

Expand on demand (rarely needed) with `--expand`:

```bash
agent-bridge read <session> --expand thoughts   # show full reasoning
agent-bridge read <session> --expand tools       # show tool output
agent-bridge read <session> --expand all
```

### Delivery cursor (exactly-once feed)

Each caller has a per-session **delivery cursor**. Commands stream from the
cursor and **ack only after the content is flushed** to the host, so the cursor
advances on *confirmed delivery* -- never on server-side production. This gives
one contiguous, gap-free, duplicate-free stream:

- Killing the consumer mid-stream (Ctrl-C / SIGKILL / terminal close) leaves the
  cursor where it was; the next `read` resumes **exactly** where the host left
  off -- nothing skipped.
- A service restart mid-workflow is survivable: the client reconnects and
  resumes from the acked cursor (state lives in SQLite).
- Random-access reads (`read --range A:B`, `read --event N`) are the **only**
  way to re-read consumed content and never move the cursor.

The caller identity keying the cursor comes from `--caller`, else the current
worktree (`agent-worktrees get worktree-dir`), else a shared per-session default.

### Remote Bridge carrier operations

Remote consumers use the local Agent Bridge daemon rather than constructing SSH
commands or learning carrier details. The initial surface is intentionally
narrow and read-oriented:

```bash
agent-bridge remote status example-host 11111111-1111-1111-1111-111111111111 \
  --caller-id supervisor.lane-a --json
agent-bridge remote live-session example-host 22222222-2222-2222-2222-222222222222 \
  --json
agent-bridge remote events example-host 11111111-1111-1111-1111-111111111111 \
  --caller-id supervisor.lane-a --json
```

`host` is a topology machine key for a single-environment machine, or an exact
SSH alias. Multi-environment machines require the alias so Windows, WSL, and
Linux Bridge daemons cannot be confused. Session arguments are exact
hosting-Bridge IDs. Status, live-session resolution, event IDs, event names,
payloads, and timestamps come unchanged from the hosting Bridge. The local
daemon owns one shared reconnecting carrier per normalized SSH identity and
does not create another session or event ledger.

Every event consumer supplies its own stable `caller_id`. Remote delivery uses
that identity's hosting-Bridge cursor and acknowledges only after local output
has been flushed. Carrier reconnect starts from the hosting Bridge's durable
acknowledged cursor; a local daemon cutover is likewise recoverable because a
replacement daemon reuses the same remote cursor authority. Event-log rebuild,
cursor invalidation, and non-contiguous replay produce a cursor-neutral
`bridge_control` envelope with `action=full_reconcile`; they are never reported
as a quiet empty stream. The HTTP equivalents live below
`/api/v1/remote/{host}/...` and require the ordinary local bearer token.

### Bounded result snapshots

For an actual pending interactive `ask_user`, use the separately qualified
[live question answer path](docs/live-question-answers.md); passive history is
not answer authority.

`result` is the cursor-neutral answer to "what did this delegate produce?":

```bash
agent-bridge result <session-or-worktree>
agent-bridge result <session-or-worktree> --json
agent-bridge result <session-or-worktree> --position <opaque-position>
agent-bridge result <session-or-worktree> --expand <opaque-detail-ref>
```

The fixed-size response combines current lifecycle/attention state, bounded
active-work and pending-input fields, the latest completed turn, and a collapsed
increment of recent work. Reasoning and verbose tool output stay out of the
ordinary result path; each projected event and completed turn carries an opaque
detail reference for explicit expansion. Bridge-owned sessions recover durable
turns and event positions. Represented interactive sessions use the same shape
but explicitly report process-lifetime retention, read-only requests, and
unavailable durable recovery.

Positions are bridge-issued and must not be parsed or compared across targets.
They do not read or advance a delivery cursor. A resync rebuild invalidates an
older position explicitly instead of reusing its event number for different
history. A represented process replacement uses a new session ID and therefore
a new position scope; PID-mismatched re-registration is rejected. Empty logs
return no position until the first event establishes an observable origin.
Result detail expansion never returns reasoning or nested-agent events.

### Attention waits

Bare `wait` keeps its historical meaning: stream the current turn until it
settles. Explicit attention flags opt into the cursor-neutral attention
contract:

```bash
agent-bridge wait <session> --attention input_required
agent-bridge wait <session> --attention failed --attention stopped
agent-bridge wait <session> --all-attention
agent-bridge wait <session> --all-attention --json
agent-bridge wait <session> --all-attention --position <opaque-position>
```

The selected stable reasons are `turn_complete`, `turn_cancelled`, `failed`,
`input_required`, `permission_required`, `unreachable`, `policy_required`,
`contract_changed`, `stopped`, and `ended`. `ended` is reserved but does not
settle in the current production lifecycle because deliberate retirement
deletes the session and its history; callers that need a replayable terminal
boundary should select `stopped` until terminal-retention ownership lands.

Human mode retains one SSE delivery loop, renders and acknowledges through the
settlement boundary, then exits. JSON mode uses only the authenticated bounded
attention request and never reads or advances a delivery cursor. A service
restart is retried from the opaque attention position. A deliberate handoff
continues on a compatible successor; explicit protocol rejection settles as
`contract_changed`, while inconclusive discovery/reachability remains
recoverable. Timeout returns `settled: false` with the latest position rather
than inventing a timeout reason.

The authenticated API is
`GET /api/v1/sessions/{session-or-worktree}/attention` with repeatable `reason`,
optional `position`, and bounded `timeout_seconds` query parameters. A live
manual permission can be resolved through
`POST /api/v1/sessions/{session}/permission` using the correlated `request_id`
and one advertised `option_id`.

### Phased timeouts

`send` distinguishes phases so a slow codespace cold-start is not mistaken for a
hung turn. Configure in `~/.agent-bridge/config.yaml`:

```yaml
timeouts:
  codespace_boot: 300   # waiting for a Shutdown codespace to boot
  ssh_connect: 120      # establishing SSH (patient: wake-on-LAN / ProxyJump)
  session_start: 240    # ACP handshake (client start + initialize)
  session_new: 1200     # cold ACP session/new (large-workspace + skills load)
  command: 1800         # a single turn/command to complete
```

### Remote Session Host authority

A remote Session Host is the durable owner of its Copilot child. Each running
host publishes a mode-0600 record under the remote user's mode-0700
`~/.agent-bridge/session-hosts/` catalogue. The record names the bridge session,
host/child PIDs and process-start identities, host port, protocol/build version,
working directory, and credential-relay reverse forwards. It also carries the
private ATTACH nonce; diagnostics must redact that field.

Fresh remote hosts use the current compact Driver core with native ACP
lifetime, matching fresh local hosts. Before provisioning or child launch,
Bridge executes the staged archive's `--support-json` with isolated Python
and requires headless native ACP, TCP-frame transport and ACP lifetime.
Disconnect and legacy reap hints do not expire these hosts; automatic idle
retirement remains unavailable without qualified structured pending-work
evidence. Explicit owner termination remains supported. The compatibility
receiving export and already-running legacy hosts keep their original
disconnect-reaping contract; reconnect never replaces them just to change
lifetime policy.

Fresh portable mux receiving also carries that canonical compact core in its
existing support archive. Packaging builds it in a fresh private directory,
not the shared temporary cache; reproducible archive metadata keeps unchanged
support byte-identical across retries. The receiver requires declared headed execution,
TCP-frame transport, CLI lifetime and native-child receipts before preparing
prerequisites or creating the private mux. The pane runs the common broker,
which injects its scoped extension into the same native conversation alongside
the selected Bridge/Driver extensions. The original attempt retains the core,
broker state, socket and registration; unsupported support never falls back
to direct Copilot creation. Reuse observes the retained mux without another
broker or seed. Already-running portable attempts keep their original custody.
Fresh execution refuses `--no-experimental` before prerequisite, registration
or mux effects because the broker requires its launch-injected extension;
retained reuse does not change the original session's options.

`build_mux_launch(..., prefer_native_connector=True)` opts a new portable attempt
into capability-selected Driver connector composition. Its default remains
`False`. Both the exact Core's `headed_connectors` declaration and the selected
support archive must offer `driver-native-v1`; an older Core or payload retains
the legacy launch. Invalid capability shapes refuse before mux creation. The
original attempt retains the choice, request identity and Core digest, so
retries or rollback cannot silently change an already selected sender.
A preferred pane with a missing retained selection refuses instead of falling
back to the legacy extensions.
For a selected composed launch, Bridge's SDK facade is passive and the staged
Driver connector owns its coordination hooks, `/peer` and native observation.
Delivery uses the same headed adapter as ACP, retaining native-consumption
receipts, startup and takeover fences. This does not disable installed plugins
or change other sessions; native loadout qualification and global migration
remain separate from the optional source path.

After a frontend restart, agent-bridge first reattaches from its local HostIndex.
If that row was lost but the session DB survived, it inspects the far-side
record for an already-running CodeSpace, validates boot/PID identity, rebuilds
the ACP and relay forwards, and adopts the same child. A transport failure is
inconclusive and blocks duplicate spawn; only confirmed host death permits
pruning, with an explicit process-group reap if the owned child survived.
Startup inspection never wakes a stopped CodeSpace; explicit resume may wake
and revalidate it.

Plain `stop` retains a reattachable Host. Explicit `stop --reap-host` instead
waits for remote Host/child retirement confirmation before reporting success
and removing the Host record. A failed or unverifiable reap returns an error
and retains the conversation, record and target ownership for recovery. A
missing Host record with retained connection custody is also inconclusive,
not evidence of retirement. After confirmation, the connection lock is freed;
the resumable conversation and its provider claim remain reserved. Active
background work still blocks non-forced stopping, and unrelated sessions are
not retired. This does not change redeploy detach or authorize a fresh
conversation when same-session recovery fails.

For a stopped trusted-container session, resume first re-resolves the provider's
current serving generation. If credential relay is enabled, it replaces the
session's reverse-forward against the daemon's current live relay and proves the
container-side loopback listener accepts before ACP is marked ready or a queued
prompt is delivered. Relay setup or verification failure aborts the resume
explicitly; relay-disabled fleets keep the auth-light path.

### Session retention & garbage collection

`sessions.db` is a *relay log* of cross-agent turns/events -- not the canonical
Copilot session history (that lives in each target's `~/.copilot/session-state`
and is archived separately). Left unbounded it grows monotonically: SQLite never
shrinks the file, so a large dispatch can leave **tens of GB** of freelist pages
behind even after the session ends.

The daemon garbage-collects automatically: it prunes the relay metadata for
**terminal** sessions (`ended`/`failed`/`stopped`) older than the retention
window, then VACUUMs to return freed pages to the OS. GC runs on **startup**, on
a periodic **sweep**, and on demand via `agent-bridge gc`. Live sessions (and any
with a still-running client) are never touched. Configure in
`~/.agent-bridge/config.yaml`:

```yaml
retention:
  enabled: true
  max_age_hours: 168       # prune terminal sessions older than this (7 days)
  statuses: [ended, failed, stopped]
  vacuum: true             # compact the DB after pruning
  vacuum_min_free_mb: 128  # only VACUUM when freelist exceeds this
  sweep_interval_hours: 12 # background sweep cadence (0 = startup + manual only)
```

## Connection pipeline & diagnostics

`agent-bridge logs` discovers local application, archived and known unmanaged
native/fallback diagnostic locations as JSON, without starting a service or
creating files. Explicit daemon startup adopts bounded, off-thread application
logging under the effective config root's `logs/diagnostics/daemon.jsonl`.
The shared owner-injected policy retains records by 30 elapsed UTC days;
ordinary `diagnostic_buffer_callbacks` log records expose buffer counters and
sanitized storage errors without changing the health wire contract.
This does not adopt raw stdout/stderr, installer attempts or session-child logs.
See [Application diagnostics](docs/diagnostic-logs.md) for async bounds, text/
JSON compatibility, explicit retained-spool API and remaining qualification.

For carrier EOF/timeouts and apparently unavailable peers, use
[transport failure classification](docs/transport-diagnostics.md) before
concluding that a hosting Bridge is down. It separates local service health,
transport progress, carrier negotiation, hosting-service response and operation
acceptance, including Windows SSH diagnostic-handle interference.

Bringing up a remote agent passes through seven distinct stages, each with its
own patience/fail-fast profile. agent-bridge records a `connect_checkpoint`
event (`started` / `reached` / `failed`, with `elapsed_ms`) at every stage —
into both the daemon log and the session's event feed — so a failure says
*exactly* which stage broke and whether a retry could help, instead of an opaque
"agent died, trying a new session".

| # | Stage | Behavior |
|---|-------|----------|
| 1 | connect-bridge | CLI → service. Transient on restart → short **grace + retry** (client side). |
| 2 | bridge-to-sshmgr | In-process hand-off. Reliable → **fail fast**. |
| 3 | ssh-to-target | ssh-manager → SSH. Boot / wake-on-LAN / ProxyJump → **patient retry** to `ssh_connect` deadline, then a staged retryable failure. |
| 4 | target-auth-env | Auth relay + env on target. Dead relay → **instant fail** (not retryable). |
| 5 | target-binstub | Binstub / folder present. **Instant fail** if missing. |
| 6 | worktree | Create/resume worktree. Failures **propagate**, no retries. |
| 7 | launch-acp | Launch Copilot ACP: handshake bounded by `session_start`, the cold `session/new` bounded by the larger `session_new`, then fail fast. |

On failure, a `connect_failed` event carries `{stage, stage_name, retryable,
message}`. A host agent can surface the connection checkpoints with
`agent-bridge read <session> --expand all`.

Worktree resolver failures retain their nonzero exit code and connection stage.
The bridge prefers a bounded `error` message from independently framed JSON
stdout, including a string `stage` or `code` when supplied, and appends a short
stderr diagnostic.
ANSI/control normalization precedes credential redaction. Launch-plan
environment dictionaries, nested fields from malformed JSON, and opaque stdout
are never echoed as failure diagnostics.
Known-value filtering also uses the supplied local resolver environment or
configured SSH target environment. Overlapping values are replaced longest-first
in one pass; this does not fetch the target's full remote environment.

Acquisition worktree-owner failures use the same formatter, retain the observed
exit code, and cap the final message at 1,500 characters after redaction.
Typed preparation/pending outcomes, timeout uncertainty and successful-response
validation are unchanged. Before propagating a captured failure, the
`agent-bridge` logger emits one `worktree_owner_failure` record: an allowlisted
operation name, a generated diagnostic correlation ID (not an owner identity or
receipt), reason, observed exit code, elapsed milliseconds, capture-completeness
and stream byte counts, bounded structured `owner_error`, and separately bounded
`stderr`. Timeout, cancellation and capture errors log unavailable streams as
null; capture completeness or a process exit never proves the native effect.
Successful responses are not dumped.

Records use the existing formatter's error/message/stage/code allowlist,
normalization and credential redaction before its bounds: 800 message characters,
80 per stage/code label and 400 stderr characters, plus truncation indicators.
Records use ASCII-safe JSON, preserving valid escapes with legacy Windows
stderr encodings as well as UTF-8. After redaction and the character bounds,
JSON-escaped string budgets are 4,608 bytes for `owner_error` and 2,048 for
`stderr`; oversized fields elide their middle, retaining the error lead-in and
trailing stage/code labels. Each diagnostic record remains below 8 KiB encoded
as UTF-8 or through an ASCII-compatible sink. Raw envelopes, opaque stdout,
argument lists and environment dictionaries are not serialized.
The existing CLI logging configuration routes these records to stderr; the
installed Windows supervisor redirects it to `agent-bridge-err.log` beside its
PID file. Standard logging handler flushing/error handling and the service's
existing log-file lifetime apply: this adds no rotation, aggregate size bound,
fsync guarantee or permanent receipt history, and a service relaunch may replace
the file. An operator disabling the logger or a failed logging sink still limits
observability. This improves future evidence retention; it does not reconstruct
lost output, prove no launch occurred, or authorize retrying an uncertain operation.

Version-skew fallback never drops a supplied `--owner-ref` or
`--caller-worktree`. Such requests fail closed when the resolver rejects their
flags. Only an ownerless, callerless request rejected by the argument parser
for `--bridge` may retry using legacy flags. This protects ownership metadata;
it does not add cross-registry allocation authority or receipt reconciliation.

### On-device breadcrumb

Just before the remote binstub runs, agent-bridge writes a timestamped
"reached-device" line (with the session id) to
`$AGENT_BRIDGE_CONNECT_LOG` (default `~/.agent-bridge/connect.log`) on the
target. If a launch hangs or fails opaquely, SSH into the target and check that
log to confirm the connection actually reached the device (and roughly when) —
distinguishing an unreachable host from an on-device failure.

## External ACP clients (WebSocket) & status UX

agent-bridge speaks the [Agent Client Protocol](https://agentclientprotocol.com/)
to its downstream agents, and re-exposes that surface so **any ACP client** can
drive a remote agent through the bridge — for example
[acp-ui](https://acp-ui.github.io/), a browser ACP chat client.

**Endpoints** (JSON-RPC 2.0 over a WebSocket, newline-delimited frames):

| URL | Target |
|-----|--------|
| `ws://<host>:<port>/acp/<agent>` | spawn a fresh session for a registered agent |
| `ws://<host>:<port>/acp/session/<session-id>` | *adopt* an already-running bridge session (observe/steer) — it is **not** stopped when the client disconnects |

Use the port printed by `agent-bridge status`, `agent-bridge token --verbose`,
or `/ui`; the default service port is dynamic unless pinned in config.

**Auth.** Browsers cannot set WebSocket headers, so the bridge token is carried
as a `bearer.<token>` WebSocket subprotocol (acp-ui's convention); a plain
`Authorization: Bearer <token>` header is also accepted for non-browser clients.
The server negotiates the `acp.v1` subprotocol. Print the token with
`agent-bridge token` (it lives in `~/.agent-bridge/auth.yaml`).

**Control surface.** `GET /ui` (open it signed in with `agent-bridge ui`) is a
dependency-free task board for the sessions registered with this bridge: each
worktree task with its orchestrator and supervised venue workers, a session
viewer that collapses tool calls, new/resume/rename task verbs over the
`agent-worktrees` CLI (`/api/v1/ui/workspaces`, `/api/v1/ui/tasks`), and the
ACP agent/session URLs to paste into acp-ui. New task offers the task modes a
repository declares in `.copilot-extensions/agent-bridge/task-modes.yaml`
(`ui_task_modes.py`: an id, label, description, and first-message template the
bridge fills in; the page never sends a template). An earlier task shows its
last session's transcript read back through the cold-store provider seam
(`/api/v1/ui/sessions/{id}/history`, mapped to the live stream's kinds and
bounded) and its branch's own commits (`/api/v1/ui/tasks/{id}/commits`).
The page, scripts, and stylesheet
ship as package data (`ui_static/`) served from a fixed allowlist under a CSP
with no inline code; they carry no data. Data comes only from the
token-protected `/api/v1` routes, and the task-launching verbs additionally
require a same-origin request and are rate limited.

> Hosted acp-ui is served over HTTPS, which (per the browser mixed-content rule)
> can only dial `wss://` — not `ws://localhost`. For a local bridge, use the
> acp-ui desktop app / `npm run preview:web`, or expose the bridge via a `wss://`
> tunnel. acp-ui's "http (remote)" transport is not yet implemented upstream, so
> only the WebSocket transport is wired today.

> Enabled by the pure-Python `wsproto` dependency (uvicorn keeps its plain h11
> HTTP path; no native build, preserving win-arm64 support).

## Getting Started / Usage

Start with [Getting Started](docs/getting-started.md) for the standalone install
and first health check. Then use the [`agent-bridge` skill](skills/agent-bridge/SKILL.md)
and [CLI reference](skills/agent-bridge/references/cli-commands.md) for
day-to-day dispatch, live-session messaging, handoff, and service control.
`agent-bridge handoff-request` is an additional external control-plane seam: a
different extension-enabled session that already stored a durable baton can ask
the bridge to roll a worktree's current ACP session in place and seed the
successor with an exact supplied opening prompt. This does **not** replace or
power agent-bridge's own ACP auto-handoff path: ACP-hosted children still rely
on the bridge's internal context-pressure detection and self-authored brief
flow, independent of Copilot CLI extension activation.
Use [`agent-bridge-troubleshooting`](skills/agent-bridge-troubleshooting/SKILL.md)
for wedged dispatches, resume issues, relay/auth failures, and repair drills.

The native installers also accept
[prepared merged-source payloads](../../tools/prepare_runtime_source.md).
These use a source-qualified immutable runtime generation without changing
the package version or Copilot's plugin-content source. The `runtime-source`
bounded suite exercises the actual Windows and POSIX identity/manifest
functions; this optional source path does not change ordinary installation.

For an externally stopped Windows closed-wheel update, the native installer
supports [`-NoService`](docs/architecture.md#installer-actions) on `install` and
`update` with complete wheel inputs. It prepares the runtime without changing
service lifetime or scheduled-task holds; the caller must restore and verify
the services it stopped. Ordinary standalone behavior is unchanged.

## Docs

| Document | Description |
|----------|-------------|
| [Getting Started](docs/getting-started.md) | Install, configure, start the service |
| [Architecture](docs/architecture.md) | Service design, API reference, deployment |
| [Delegated-agent contract](docs/delegation-contract.md) | Current-to-target lifecycle, identity, attention, and idempotency semantics |
| [Machine Configuration](docs/machine-config.md) | Topology setup -- machines.yaml, agents config |
| [Federation hub caller credentials](docs/federation-hub-auth.md) | Independent caller admission and private stdin delivery |

## Skills

| Skill | Description |
|-------|-------------|
| `agent-bridge` | CLI control plane -- send/create/read/wait, sessions, live sessions, service/config |
| `agent-bridge-troubleshooting` | Diagnose and recover stuck dispatches, resume hangs, relay/auth failures, and split-brain |
| `agent-worktrees:copilot-extensions-setup` | Marketplace/runtime setup when a host needs guided installation |

Ordinary `create <target> --charter <profile> --json` without a prompt returns
the bridge `session_id`, connection/worktree identity, native conversation ID,
and observed `ready`/`status`. An idle, zero-turn creation reports
`ready: true` and `status: awaiting_first_prompt`; creation itself sends no
model prompt. Consumers must persist this identity before using ordinary
`send` for the first assigned task. A false readiness result is not permission
to send or to create a replacement.

`send <session-id> --expected-native-session-id <uuid>` (HTTP protocol 33)
admits an immediate ordinary prompt only when that exact native conversation
is still idle with a running client. Identity and liveness are checked under
the turn-admission lock. It never resumes, recreates, queues, or hands off;
`--force` and `--queue` are incompatible. Resume a stopped conversation
explicitly with `resume --strict`, then use the same guarded send. Older
daemons refuse rather than silently ignore the fence: the conditional
`/sessions/{id}/turns/native-bound` route is absent there, including after a
daemon downgrade between capability check and POST. It shares ordinary turn
admission, not acquisition or reviewer-specific transport. The successful result
carries the native UUID that admitted the turn; admission does not prove the
model completed it.

Ordinary worktree `resume` derives the exact native head from the owning
project, even when no bridge-owned record exists. It loads that conversation
headlessly by default; `--cli` resumes it in the owner's existing mux launch
path. It never substitutes a fresh conversation or takes over a live
conflicting execution leg. See the [resume command contract](skills/agent-bridge/references/cli-commands.md#session-management)
for protocol compatibility, native identity and uncertain-launch behavior.
Ordinary `resume ID` first selects a project-scoped workspace conversation
and pins its native identity through the released exact-resume operation.
It preserves the existing ACP default and explicit `--cli` choice, never ensures
a daemon and never falls back to another selector. `--bridge` explicitly
selects this default; `--legacy-selector` selects the original session/profile
contract. Original strict, hosting-fenced, writer/recovery and takeover controls
retain their existing specialized paths. Explicit `--bridge` still supports
the compatible strict and hosting options. See
[exact workspace resume](docs/target-inventory.md#exact-workspace-resume).
Retained `complete`, `completed` and `finalized` checkouts may resume the same
owner-asserted head; those lifecycle labels do not imply a changed directory.
Exact workspace/head checks and owner-fenced launch admission still apply.
The owner can refuse terminal managed workspaces; finalizing, archived and gone
records remain unavailable. Resume does not authorize cleanup or erase the
owner's remaining obligations.

## Platforms

| Platform | Service manager | Auto-start |
|----------|----------------|------------|
| Windows | Scheduled task | At-logon (15s delay) |
| Linux/WSL | systemd user unit | Enabled |
| macOS | Planned | -- |
### Independent native admission evidence

For private recovery fixtures, `native_receipt_records.NativeReceiptRecords`
provides an opt-in Python interface alongside the ordinary native send path.
Prepare a fresh owner-private directory and retain it across generations.
`submit_once` accepts only `no_resume=True`: it commits the original request
digest before its one possible submission. A repeated request can only return
the recorded receipt or query the original holder's receipt-only path.
`inspect` reads independent evidence without a running Bridge; `None` is
unknown, not proof that a prompt was never admitted. The record contains no
prompt text and must not be used to reconstruct a runnable turn or lease.
Protect and retain it for the full retry lifetime: starting with a new empty
store is not a retry of the original operation. Ordinary CLI sends do not
silently opt in. `tools/bridge_installed_receipt.py` exercises this contract
with two non-editable fixture wheels and no live agent session.
