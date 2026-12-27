# agent-vault architecture

This document describes the implementation as it exists today. It intentionally references the repo-wide patterns instead of restating their prescriptions: [service-lifecycle-supervision](../../../docs/patterns/service-lifecycle-supervision.md), [graceful-daemon-cutover](../../../docs/patterns/graceful-daemon-cutover.md), [local-endpoint-discovery](../../../docs/patterns/local-endpoint-discovery.md), and [service-transport](../../../docs/patterns/service-transport.md).

## Components

| Component | Source | Responsibility |
|-----------|--------|----------------|
| CLI | `src/agent_vault/cli.py` | Parses `agent-vault` commands, resolves the active vault on each call, cold-starts the service, performs persistent-cache tier-0 reads, and sends newline-framed JSON requests to the daemon. |
| Credential reader | `src/agent_vault/credential_reads.py` | Owns the cache-first `get` handler, pinned read-only behavior and authoritative cache reconciliation; the CLI retains its existing handler export and IPC/lifecycle seams. |
| Protected maintenance | `src/agent_vault/cache_maintenance.py` | Provides metadata-only population and verification through the selected service's existing protected-cache owner; [contract and provider-first rollout](cache-maintenance.md). |
| Maintenance caller | `src/agent_vault/cache_maintenance_client.py` | Qualifies the running provider and uses its metadata-only records when ordinary policy opts in, without local protected-cache access; otherwise the original CLI path remains. |
| Command transport | `src/agent_vault/command_transport.py` | Owns priority/discovery orchestration through explicit native dependencies and retains a command's qualified sender without fallback or rediscovery. The CLI keeps its public/native helper boundary. |
| Service | `src/agent_vault/service.py` | Owns the in-memory KeePass master-password cache and credential-value cache, verifies/unlocks databases, handles entry operations, GCM delegation, KEK operations, endpoint advertisement, and shutdown. |
| Accepted requests | `src/agent_vault/service_connections.py` | Retains accepted connections and native request futures until server shutdown actually settles them. |
| KeePassXC backend | `src/agent_vault/keepassxc.py` | Locates `keepassxc-cli` and maps service actions to `keepassxc-cli` commands. KeePassXC is the only secret-store backend today. |
| SSH key preparation | `src/agent_vault/ssh_key.py` | Validates and reuses a whole Ed25519 pair; separately confirmed first creation uses one existing create-only protected-field write. Returns public metadata, not private material or enrollment authority. |
| Config resolver | `src/agent_vault/config.py` | Resolves database, group, vault name, port, runtime paths, and config files from env, repo config, extension config, global named vaults, and defaults. |
| Installer/bootstrap | `scripts/install.ps1`, `scripts/install.sh`, `scripts/bootstrap-check.*` | Creates/stamps the runtime, deploys binstubs, records a deploy manifest, installs platform supervision, and reconciles version drift. |
| Dependency selection | `scripts/runtime_profile.py` | Persists explicit base/SSH installation policy and passes the selected extra to the canonical immutable constructor while the native lifecycle retains activation and service ownership. |
| Prepared-source target | `scripts/runtime_source_target.py`, `runtime-source-target.json` | Declares the existing source-target contract, binds planned source/profile to the installer and records slot evidence before canonical completion. |
| Extensions | `src/agent_vault/extensions.py`, `src/agent_vault/core_ext.py` | Provides opt-in hooks for unlock providers, daemon actions, transports, config/cache sources, CLI commands, startup hooks, and optional core delegation. |

## Runtime layout and install modes

Identity pins cross the actual payload dispatchers through shared pure
`identity_context.py` validation, invoked by
`scripts/validate_identity_cache_context.py` after the existing installation
primitive selects the owning cell. Gates preserve only the exact database/cell
identity cache scope and reject foreign or malformed pins. Delegated
`identity-key setup --require-running` checks an existing service without
activation; gates also refuse first-use provisioning for that option.
Independent provisioning/start remains outside the contained consumer lifetime.

Default runtime home is `~/.agent-vault` (`%USERPROFILE%\.agent-vault` on Windows). Binstubs are written under `~/.local/bin`:

- POSIX: `agent-vault` plus `vault-askpass`.
- Windows: `agent-vault.ps1` plus `agent-vault.cmd`.

The installer always uses a versioned runtime slot (`~/.agent-vault/versions/<version>`). `scripts/versioned_runtime.py` publishes the active version with `current-version`; POSIX also exposes a stable `.venv` symlink, while Windows deliberately has no junction and instead rewrites binstubs/tasks to the concrete version slot. It writes `deploy-manifest.json` with source kind, source path, plugin version, and runtime path.

There are two setup paths:

1. **Full install/update** (`install`, `update`, `provision`) builds the venv, installs the package, writes binstubs, writes the manifest, and installs supervision unless `--no-service` / `-NoService` is set.
2. **Stamp** writes a payload snapshot marker plus self-provisioning binstub without building the venv. The session-start hook uses this when no manifest exists so the command is available quickly; the first real command provisions the venv and then dispatches.

The runtime is standalone: neither installer nor CLI requires an `agent-worktrees` repo registration.

Standalone consumers with an independent interpreter retain the canonical
`versioned_runtime*.py` SDK family in `.runtime-bootstrap/` beside the
`agent_vault/` package. Configuration-owner discovery uses that SDK when no
interpreter-slot SDK exists. It still requires a completed owner runtime,
reads its configuration report without provisioning, and refuses owner
errors or mismatched delivered projections.

Explicit [base/SSH profiles](../README.md#dependency-profiles) add a separate
immutable slot dimension (`<package>+<profile>`, or
`<package>+<profile>.source.<commit>.<assembly>`). Unselected legacy base installs
retain their existing slot and cheap bootstrap path. Desired selection lives
under the installation root, while canonical completion/origin evidence binds
the full source and selected extras. The existing attached construction adapter
retains a completed candidate through native setup; the profile helper does not
own service startup or credential operations.
Prepared-source assertions, snapshots and redirects retain the original source
identity/version. Manifest `runtime_version` names the actual profiled slot,
`runtime_source` retains the original receipt and `source.version` remains the
package version. No receipt is fabricated by appending a profile to it.
Collected prepared-source updates use the existing version-1 target contract.
An unselected legacy base keeps its original source-qualified version; explicitly
selected profiles keep their independent dimension. Slot `runtime-profile.json`
binds profile, original source, package version and canonical completion hash.
Evidence is created only before completion and verified without rewriting on reuse.
Native start/status resolve the active interpreter read-only, not desired policy.
Windows native start uses that interpreter's CLI readiness path even when an
enabled Scheduled Task exists; task activation alone is not success. A disabled
task still refuses startup, and the CLI's exit code and project context survive.
The invocation binds the requested installation's state and IPC paths, task
name and installation identity, then restores the caller's environment.
It also mirrors the service launcher's port policy: tagged installations use
port zero rather than accepting a healthy unrelated legacy TCP listener;
untagged installations retain normal configured-port discovery.
Common PATH/pruning finalization also runs after retained profile construction.
Bootstrap currentness binds the marker and full original source receipt to the
incoming payload's exact generation, including unselected prepared-source base.
Windows ordinary stamp and direct profile construction share the same
materialized input assembly; prepared-source profiles use the canonical source
snapshot. Fingerprinting and construction read that same retained assembly,
without publishing redirects merely to prepare inputs.
Snapshot provenance remains owned by its publisher and is omitted only from
temporary construction inputs, not removed from the retained published snapshot.

## Configuration model

`src/agent_vault/config.py` resolves the active context on every CLI call. Precedence is:

1. Environment: `AGENT_VAULT` (vault name), `KPDB`, `VAULT_GROUP`, `AGENT_VAULT_PORT`.
2. The nearest `.agent-vault.json`, discovered by walking upward from the current directory.
3. Extension config sources registered via `agent_vault.extensions`.
4. Global named vaults and `default_vault` in `$AGENT_VAULT_CONFIG` or the platform config file (`agent-vault/config.json` under `%APPDATA%` or `$XDG_CONFIG_HOME`).
5. Built-in defaults (`port=19999`, no database, no group).

The resolver also supports legacy flat global keys (`kpdb`, `group`/`vault_group`, `port`). `agent-vault which --json` prints the resolved values and their sources.

## Service transport and discovery

The daemon is local-only. It serves the same newline-framed JSON protocol over the transports that are available on the host:

- POSIX: a Unix socket (`AGENT_VAULT_SOCKET`, default currently `/tmp/agent-vault-service.sock`) and an OS-assigned loopback TCP listener. If TCP bind fails but the Unix socket is up, the daemon keeps serving over the socket.
- Windows: the named pipe (`AGENT_VAULT_PIPE`, default `\\.\pipe\agent-vault`) is required before readiness. Dynamic loopback TCP is advertised as an alternate for WSL/host-boundary callers.

The resident checks launch custody before opening either listener. Windows
requires an interactive logon in the user's interactive window station, not
Session 0 or an S4U logon. Unix/WSL requires the serving user's runtime and
rendezvous directories and refuses a foreign or redirected Unix socket. Use
direct paths without parent-directory (`..`) components for these locations. When
protected caching is enabled, startup verifies the primary store read-only;
neither an in-memory cache nor an optional machine replica qualifies the
resident as the primary cache owner. A new, empty store is allowed. The
existing generation and single-writer leases serialize credential work during
replacement. `ping` reports the receiving resident's serving-context and
primary-cache startup check; an older peer without evidence is `unverified`.
WSL callers require the Windows serving-context check when the selected route
comes from the Windows rendezvous, not when it comes from a local Unix resident.

On startup the daemon writes a rendezvous file at `~/.agent-vault/run/endpoint.json` (`AGENT_VAULT_RUN_DIR` overrides) using `src/agent_vault/rendezvous.py`. Clients resolve in this order:

1. `AGENT_VAULT_ENDPOINT` explicit endpoint spec.
2. The local rendezvous file.
3. WSL-only: a Windows-side rendezvous file under `/mnt/c/Users/<user>/.agent-vault/run/endpoint.json` (or `AGENT_VAULT_WINDOWS_RUN_DIR`).
4. Legacy fixed Unix socket / TCP fallback.
5. Registered extension transports. `before_builtin=True` transports run before built-ins; default transports run after built-ins fail.

Native listeners always bind an OS-assigned dynamic loopback TCP port
(`127.0.0.1:0`) and advertise the actual bound port through rendezvous
discovery, alongside the platform's OS-native local endpoint (Unix socket or
Windows named pipe), with no firewall exposure. Static/fixed listener ports are
not supported: retained `port` values in configuration files remain client
compatibility fields only, and non-zero `--tcp-port`, `AGENT_VAULT_BIND_PORT`,
or programmatic `start_service`/`ensure_service` port arguments are refused
fail-closed.

Ordinary commands retain legacy dialing for older services, but startup
qualification requires a discovered endpoint or a selected extension transport.
An unrelated Windows/WSL listener at the legacy TCP address cannot satisfy
`start`, `ensure_service` or post-launch readiness.

Detached startup retains the lexical absolute home selection for custody
checks. A linked home or parent is refused before creating the runtime directory
or launch log; it is never rewritten to the linked target and inherited as safe.

Direct async `run_server` callers retain daemon admission through accepted
requests, including Windows named-pipe requests. Shutdown rejects new work,
closes idle connections, and settles already-started native calls and response
cleanup before removing endpoint/PID state, including after partial startup
failure. Repeated cancellation cannot cancel an admitted credential operation
or shut down an embedding loop's shared executor. The existing `stop`
acknowledgement is sent before draining; this adds no credential replay,
native-process termination, or change to password/cache custody.
Listener-close failures do not bypass draining: independent closures are still
attempted, and the exact failed closure is retried while admission remains held.
An unresolved close is not treated as stopped intake, even after native requests
finish. Once closure and owned request/connection cleanup are confirmed, the
first failure is resurfaced rather than being replaced by repeated outer
cancellation.

## Unlock, TTL, prompting, and failure mode

`src/agent_vault/service.py` caches KeePass master passwords per database path in the `KeePassXCBackend` instance. Defaults:

- [Native password-lifetime startup policy](configuration.md#master-password-lifetime-startup-policy):
  absolute expiry clears the master password and credential-value cache for that
  database, independently of daemon persistence.
- `VAULT_TIMEOUT=600`: service inactivity timeout, unless the daemon is launched with `--persistent` (the installer uses persistent mode for supervised services).
- `VAULT_PROMPT_DISMISS_COOLDOWN=120`: suppresses repeated interactive prompt popups after a dismissal/timeout.

Locked reads are fail-fast by default. For `get`, `has`, `search`, list/show, mutations, and key import/export, the daemon first runs unlock-source providers. If no provider unlocks the database and the request did not opt into prompting, the response is `ok=false`, `needs_unlock=true`, with an actionable error. Prompting happens through explicit surfaces:

- `agent-vault unlock` is provider-first, then prompts via the best reachable channel.
- `agent-vault unlock --terminal` / `--here` reads from the controlling terminal.
- `agent-vault get --prompt ...` allows a daemon-side prompt for that read.
- Mutating commands call the CLI's unlock helper before sending the mutation.

Prompt helpers are in `src/agent_vault/cli.py` and `src/agent_vault/prompt.py`. They prefer a controlling terminal when present, avoid popping an unseen GUI in non-interactive SSH, and return failure instead of stalling when no prompt path is available.

## Data operations

The daemon supports the actions registered in `VaultService.handle_request`:

- Entry reads and mutations: `get`, `has`, `search`, `list`/`ls`, `show`, `add`, `set-password`, `set-username`, `remove`/`rm`, `move`/`mv`, `copy`/`cp`.
- SSH key attachment import/export: `import-key`, `export-key`.
- Whole-pair preparation: `ssh-key-prepare`, exposed as
  [`ssh-key prepare`](ssh-key-preparation.md); optional `ssh` cryptographic extra,
  reuse-only by default, explicit initial creation and public-only response.
- Service state: `ping`, `lock`, `unlock`, `stop`.
- Protected-cache metadata: `cache-maintenance`, with running support advertised
  by full `ping`; [provider-first contract](cache-maintenance.md).
- Git HTTPS credential helper: `git-credential`, delegated to local Git Credential Manager for `VAULT_GCM_HOSTS` (default GitHub and Azure DevOps hosts), independent of KeePass unlock state.
  A noninteractive Windows helper only contacts a running owner and never
  prompts or starts a service. `CE_UPDATE_AUTH_DIAGNOSTICS=1` opts in to a
  credential-free failure marker on stderr.
- Envelope KEK: `seal`, `unseal`, `kek-list`, independent of KeePass unlock state.
- Extension actions registered with `register_action`.

`remove` and `move` are scoped to the resolved vault group unless the caller passes `--force`.

`copy` takes a destination that is either a group (an existing group, or any
path ending in `/`), which keeps the source title, or a full destination entry
path. A bare destination name resolves under the vault group like any other
bare name. `copy` is not group-scoped because it never discards the source,
and it refuses an existing destination entry rather than replacing it.
The service revokes cached values for the destination before the backend
runs. The backend stages the copy under a unique temporary title in the
destination group and renames it to the destination title only after every
field and attachment is copied; on failure the staged entry is removed.

`copy` duplicates username, password and attachments. The backend command
line cannot write custom attributes, so custom attributes, TOTP settings,
tags, expiry, icons and history are not copied. It accepts notes and URLs
only as process arguments, which other local users may be able to observe, so
`copy` refuses a source with notes or a URL unless `skip_notes`
(`--skip-notes`) or `skip_url` (`--skip-url`) asks to copy without them. A
password is sent through a line-oriented prompt, so a username or password
containing a line break or carriage return is refused rather than altered;
fields are read as raw bytes and only the CLI's own line terminator, learned
from the entry title, is removed. When a failed copy cannot confirm that its
staged entry is gone, the error names it for manual removal.
The unchanged pure group-boundary predicate lives beside entry normalization
in `config.py`; the service retains its compatibility alias.

## Persistent cache and KEK storage

The persistent cache (`src/agent_vault/cache.py`) is off unless `AGENT_VAULT_CACHE` is truthy, `AGENT_VAULT_CACHE_DIR` is set, or the native global `config.json` sets `"cache_enabled": true` (an explicit `AGENT_VAULT_CACHE` env var still takes precedence, including `0`/`false` to disable; repository `.agent-vault.json` cannot enable on-disk caching). When enabled and its encryption backend is available, `agent-vault get` checks the encrypted file cache before contacting the daemon, unless `--refresh` is used. `--cache-only` never contacts the service. Cache commands are `cache-populate`, `cache-status`, `cache-clear`, and `cache-verify` (which exits `2` when required entries are missing).

The cache file lives under the configured cache dir, defaulting to a `cache` directory beside the global config. Its Fernet key is wrapped with `src/agent_vault/kek.py`: DPAPI per-user on Windows, `0600` raw wrapping on POSIX. This is a convenience layer for locked unattended reads, not a substitute for host security and disk encryption.

On Windows without `pycryptodomex`, new caches use native user-bound DPAPI
directly (`cache_dpapi.py`), including on ARM64; no Fernet key file or vault
unlock is needed to read a populated cache. The `AVC1D` format tag distinguishes
these local caches from legacy Fernet files. Existing DPAPI caches keep their
format when PyCryptodome becomes available. Existing Fernet caches use its
AES-CBC and PKCS7 primitives with the original HMAC-SHA256 wire protocol in
`protected_crypto.py`; no key or data conversion is needed. An unavailable
legacy decoder, wrong user, or invalid DPAPI cache
must not cause replacement with an empty store. The cache is machine-local;
only the authoritative vault database and its shared credential travel
between machines.

Password replacement uses an encrypted pending journal plus a cross-process
caller lock. Cache-through writes preserve pending journals; only the owning
replacement or an authoritative live read can finalize them. Daemon responses
carry credential generations so out-of-order completion cannot overwrite a
newer cached value. Backend timeout or process loss is reconciled against
KeePass when possible and otherwise remains fail-closed until a later live read.
A mutation that waits more than 30 seconds for the daemon credential lock
expires before touching KeePass, so a caller timeout cannot leave a queued write
that commits later without an observer.

Shared owner-key provisioning is implemented in `identity_key.py`, exposed by
`identity-key context` and `identity-key setup` in the CLI and
`identity-key-setup` in the service. It uses the same credential RLock and
caller replacement lock, but only strict recursive-root listing and live
password reads establish existence; ordinary best-effort `has`/`list` helpers
are not used. First-owner consent enables create-only `add`, with the random
32-byte canonical-base64 value passed exclusively on stdin. Every attempted
add is authoritatively reread before returning. `identity_key_lock.py` uses
the existing `SingleInstance` OS lease for a stable sidecar beside the
canonical database pathname, not an installation/cache-scoped lock. The
backend rechecks absence inside that lease and keeps parent-group creation
and the single add under it, preventing two independent identity initializers
from racing KeePass snapshot writes. Contention is bounded and fail-closed;
the persistent non-secret sidecar is not unlinked. This does not fence
noncooperating GUI/CLI writers or independent synchronized copies.
CLI cache reconciliation
persists only the selected password; service key responses remain on the
credential IPC boundary and CLI JSON never carries the key. The read-only
context returns versioned, explicit pinned selection metadata, including empty
name/group values. A single validated `AGENT_VAULT_PINNED_CONTEXT` JSON value
owns database/group/vault/port selection independently of conflicting legacy
environment variables, and is honored by normal cache-only `get` readers.
Pinned reads fail closed on malformed metadata or missing selected cache
entries instead of performing legacy entry migration into a different group.
The persistent cache's readonly mode also disables legacy wrapping-key
rewrites and refuses corrupt protected stores rather than reporting them as
misses; absent caches never provision files on a read. Setup preflights the
existing cache through that strict read path before any vault contact and
reports cache-read versus cache-population failures separately.
Identity context allocates a separate protected-cache directory under the
selected cache root's `identity/<digest>` namespace. The digest includes
canonical database path, runtime home and installation ID because ordinary
cache records identify only entry/field, not database. Explicit cache roots
are scoped too; already-pinned callers reuse their exact emitted directory.
The identity CLI instantiates that selected cache directly for population,
while legacy global-cache selection and contents are unchanged.
See [shared owner-key setup](../README.md#shared-owner-key-setup) for exact
flags, synchronization constraints and result shapes.

`seal`/`unseal` use named 32-byte KEKs stored beside the config
(`AGENT_VAULT_KEK_DIR` overrides). They use PyCryptodome's AES-256-GCM with the
unchanged `AVK1 || nonce || ciphertext || tag` layout and KEK-name associated
data. Existing wrapped keys remain unchanged. KEKs are independent of KeePass
master passwords, so these commands work while the vault is locked.

## Lifecycle tier (declared, per `service-lifecycle-supervision`)

- **Default tier: 2 — scheduled activation**, layered around the tier-1
  user-mode ensure path. `install`/`update`/`start`/session-start readiness
  all converge on the same non-elevated daemon-start path (#1836); the
  scheduled trigger adds an at-logon start; it is not required for an
  interactive start or stop. On Windows it also owns headless activation.
- **Availability promise:** starts with the user's session; restarts on
  logon; does **not** survive full logout (the daemon exits when the
  session ends) and does **not** start before login. This matches the
  vault's own security posture — the unlocked master secret is memory-
  resident and deliberately does not persist across a real logout.
- **Windows:** Scheduled Task `AgentVault`, `AtLogOn` trigger, 15-second
  delay, interactive and non-elevated (`RunLevel Limited`), running the resolved
  version-slot Python via `conhost.exe --headless`.
- **POSIX:** systemd **user** unit `agent-vault.service` (no system-level
  unit, no root requirement).
- **No escalation:** no concrete requirement for pre-login startup, a
  system identity, or container isolation has been identified, so this
  stays at tier 2 — an escalation to tier 3 (system service) or tier 4
  (container-managed) would be a deliberate, separately-justified change.

## Supervision and updates

The POSIX installer writes a systemd user unit (`agent-vault.service`) when systemd is available. It runs:

```text
/bin/sh <runtime>/bin/vault-service.sh <selected-slot-python> <runtime> --foreground --persistent --handoff-stdin --configuration-root <configuration-root>
```

The installed helper selects the completed slot's shared OS-cache policy or
disables bytecode writes for an unsealed or older provider before invoking
`agent_vault.service`. The unit's selected runtime and captured configuration
remain explicit; no resident cache collector is added. The POSIX unit carries
the Unix socket path. It does not emit the Windows named-pipe directive.

The Windows installer can register an `AgentVault` scheduled task, triggered at
logon with a 15-second delay. Its stable `service.ps1` launcher resolves the
selected version slot at each start. The default task keeps its registered
launcher when the install-footprint selector redirects the runtime.
The Vault task does not inherit the machine's S4U preference. A headless
`start` or selected-generation activation may ask the registered task to run;
it first requires an enabled, limited interactive task registered to the current
Vault user's Windows SID and whose only action runs
this installation's launcher. It waits for the selected, verified resident
and never spawns a Vault in the headless logon as fallback. If there is no
usable task or signed-in desktop, start from the user's interactive session
or repair the interactive task through normal installation management.

`--no-service` / `-NoService` installs a client-only runtime. Even without
supervision, the CLI can cold-start from an eligible serving context.

Cold-start and Windows self-daemonization use the shared resident launcher from
the owned vault runtime directory. A pinned package-root bootstrap retains the
client's trusted implementation in vendored layouts without importing a
same-named package from the runtime directory or changing the daemon's cwd.
PowerShell installer finalization calls only an already-loaded construction
handler; a source-only stamp does not discover or import ambient cleanup modules.

Windows updates now use incoming-first generation endpoints, shared work
exclusion and predecessor self-retirement. Versioned auth-state transfer uses
the shared private native channels rather than the ordinary service pipe.
[Runtime replacement](runtime-replacement.md) owns the protocol, expiration,
readiness distinction and qualification bounds. POSIX/systemd still uses its
legacy restart/carrier implementation; migration remains open rather than
being described as zero-downtime or private-channel qualification.

## Invariants

Binding, must-always-hold rules (the interim Design-Contract home until a
`specifications/` layer exists). A change that violates one is wrong even if it
passes tests.

- **The unlocked master secret never leaves a trusted local, authenticated
  channel.** The vault holds an unlocked master password + a warm credential
  cache in process memory only. During a zero-downtime cutover (#743) the
  outgoing (active) generation may hand that unlocked state to the incoming
  generation **only** over a transport we can prove is access-gated to the owner
  — the shared private native channel, or the legacy owner-gated AF_UNIX export
  — and **never** over a non-loopback socket, plain loopback TCP, the
  network, a file on disk, an environment variable, a log line, or any third
  party. The ordinary Windows service pipe remains **excluded**; the separate
  private channel has owner-only security and native peer authentication.
  A host without a qualifying transport safely degrades to re-unlock.
  The secret is transferred, used, and dropped; it is not persisted by
  the handoff. (The opt-in persistent cache is a separate, explicitly-encrypted
  surface and is unchanged by this.)
- **One credential-work owner per installation.** Generation endpoints may
  overlap, but the durable-home work lease excludes concurrent writers. Failed
  pre-publication construction preserves the old route; confirmed supersession
  commits forward and never reactivates a displaced writer.
- **Compatible handoff preserves the original auth lifetime.** If the
  incoming generation cannot obtain compatible, unexpired state from the outgoing one, it
  falls back to the existing behavior (provider unlock, opt-in cache, or a single
  prompt). Auth handoff is not a prerequisite for incoming startup or old-build
  retirement.

## SUDO_ASKPASS

`install.sh` writes `~/.local/bin/vault-askpass`. The helper sets `VAULT_NONINTERACTIVE=1` and executes:

```bash
agent-vault get "${VAULT_SUDO_ENTRY:?set VAULT_SUDO_ENTRY to your sudo KeePass entry path}" password
```

It is Linux/WSL-only and has no default entry.

## Extensions and optional core delegation

Extensions are discovered from Python entry points in the `agent_vault.extensions` group and from `AGENT_VAULT_EXTENSIONS` (`module` or `module:callable`, comma-separated). Loading is idempotent and fail-open.

A separately packaged provider can be another explicit root in an admitted
[complete native wheel profile](../../../docs/install-contract.md#native-closed-wheel-inputs).
The [contained construction case](../tests/native/test_runtime_extension_package.py)
builds and reuses an immutable candidate, then discovers its installed entry point
without activating a service, invoking the provider or publishing commands.
An independent negative-control child deliberately invokes the synthetic provider
through the registry to verify that its nonzero exit cannot be swallowed.
This qualifies construction and discovery, not feed/release approval, Source
association, persistent adopter selection across updates, or live adoption.
Those remain the existing installation and lifecycle owners' responsibilities;
do not modify a completed slot or add an ambient import-path override.

Hook categories implemented in `src/agent_vault/extensions.py`:

| Hook | Register method | Consulted |
|------|-----------------|-----------|
| Unlock-source provider | `register_unlock_provider` | Before interactive unlock prompting. |
| Protocol action | `register_action` | Before the unknown-action fallback. |
| Client transport | `register_transport` | Before or after built-in transports, depending on `before_builtin`. |
| Config source | `register_config_source` | Below repo config and above named-vault base. |
| Cache source | `register_cache_source` | During `cache-populate` / `cache-verify`. |
| CLI command | `register_cli_command` | After built-in argparse verbs. |
| Startup hook | `register_startup` | Once after listeners bind and endpoint discovery is advertised. |

`src/agent_vault/core_ext.py` registers the built-in optional core-delegation transport. `AGENT_VAULT_CORE_ENDPOINT` or a core rendezvous file under `~/.agent-vault/core` selects a remote/containerized daemon speaking the same protocol; `AGENT_VAULT_CORE_TOKEN` attaches an optional bearer token; `AGENT_VAULT_CORE_TIMEOUT` bounds the round trip (default 30 seconds). It is a fallback transport, so a local daemon wins and an absent/unreachable core degrades to the local path or a normal error.

## Troubleshooting surfaces

There is no `agent-vault doctor` command in the CLI today. Use:

- `agent-vault which --json` for config resolution.
- `agent-vault ping` for daemon PID, TTL, cache count, status, and transport.
- `agent-vault cache-status --json` for persistent-cache enablement and location.
- `scripts/install.ps1 -Action status` or `scripts/install.sh status` for deployed version, binstub, KeePassXC prerequisite, and supervised service state.
- Service logs from `AGENT_VAULT_LOG` or the platform default (`agent-vault-service.log` under `%TEMP%` on Windows, `/tmp` on POSIX by default).
