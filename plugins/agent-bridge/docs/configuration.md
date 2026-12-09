# Bridge configuration reference

The qualified Worktrees configuration report is optional: a recognized older
peer without `--configuration` contributes no extra layer, preserving native
files/defaults. Binding/refusal, malformed or unsafe data and wrong-cell reports
still fail. Optional absence never qualifies an unvalidated delivered projection.

[`src/agent_bridge/config.py`](../src/agent_bridge/config.py) owns human-authored
configuration loading. [`models.py`](../src/agent_bridge/models.py) defines
`ServiceConfig`, `TopologyProfile`, `RepoBridgeConfig` and nested field schemas.
[machine-config.md](machine-config.md) is the canonical complete topology,
adoption, machine identity, legacy roster and source-path reference.

## Windows scheduling (installation-local)

Set `windows_scheduled_task` in the installation's native `config.yaml`:

- `preserve` (default/unset): never create a missing task; leave any existing
  registration, custom definition and enablement unchanged.
- `enabled`: provision a missing task. Normal updates retain existing tasks;
  deliberate definition repair remains `install.ps1 provision`.
- `absent`: unregister only a task validated as this installation's own.
  Foreign/ambiguous tasks and removal failures are errors, never force-purged.
  Task-query permission/CIM failures or an unavailable ScheduledTasks module
  also refuse retirement; they are not evidence of absence. Default `preserve`
  remains usable without the module.

This changes the previous default: clean install, first-use provisioning and
repeat update no longer create logon tasks. On-demand `agent-bridge service
start` and the installer's native direct-start fallback remain available without
Task Scheduler, local-account setup or administrative rights. Existing explicit
`-NonInteractive` / `AGENT_BRIDGE_NONINTERACTIVE` scheduling opt-ins are retained;
an explicit `absent` selection wins over that compatibility opt-in.
Automatic bootstrap does not manufacture that opt-in for drift or incomplete
installs; its windowless PowerShell host is independent of service scheduling.

After editing configuration, `scripts\install.ps1 schedule` reconciles task
policy alone. With `absent` it does not stop a running daemon, delete runtime
or state, or change activation/maintenance policy. Install/update/provision
also reconcile the selection, including content-match fast paths.
Provision serializes policy reads and task changes with install/update/schedule.
Self-elevating repair releases that lock before elevation, then re-enters provision
to recheck current policy, ownership and holds under the lock. Task ownership
requires the actual PowerShell script operand (including supported conhost
wrapping), not an owned path forwarded to a foreign script.
Repair assessment and elevation retain the selected installation's exact task
name; an available installed task-name binding must agree with that selection.

A disabled existing task retains an independent startup hold: provisioning
does not enable it, installer startup does not bypass it, and absence refuses to erase
that intent. Deliberately clear the disabled intent before task retirement;
absence is not a service-disable switch. Maintenance/automatic-update holds
retain their existing owner and scope. No replacement supervisor is installed.

## Files and selectors

The installation's `config.yaml` (legacy standalone `~/.agent-bridge/config.yaml`)
contains service settings and named topology profiles. `install_paths.py` owns
installation-root selection; reading portable preferences cannot replace a
cell-owned root, database, auth file or routing record.

Repository ordinary spawn defaults use
`.copilot-extensions/agent-bridge/config.yaml`, then legacy
`.agent-bridge/config.yaml` only when canonical is absent. The explicit
installation-marketplace overlay is
`.copilot-extensions/agent-bridge/marketplaces/<marketplace-id>/config.yaml`.
`load_repo_bridge_config` deep-merges mappings, atomically replaces lists and
scalar/null values, and applies the native Pydantic schema. Missing repository
source is optional; malformed-present or unavailable source refuses preference
authority fallback. Repo `preference_source` is forbidden at the root; the
native `default_env` policy selector has its own validated contract.

Machine-profile spawn defaults and explicit agent entries retain their native
roster precedence; command-line `--project`, qualified `<repo>@<venue>`,
`--machines-yaml`, `--agents-config` and explicit spawn arguments remain
invocation selections rather than another portable tier. Existing stateless
topology path inheritance may point to admitted knowledge state; it does **not**
itself graft repository preferences. `config adopt` writes only the user
profile and does not modify repositories or create a knowledge binding.

### Worktree capability in the agent catalog

An ordinary entry in the selected `agents_config` JSON may declare
`"supports_worktrees": true`, `false` or `null`. Namespace providers may
declare the same nullable field in their existing list rows. Only booleans
and null are valid; strings and numbers are not coerced. Omission means
unknown, including topology-derived agents without an explicit declaration.
Project, root, transport, spawnability and discovery flags do not imply it.

The ordinary/namespace list, roster cache and applicable detail response
publish that declaration as `supports_worktrees`. Remote ACP catalog entries
publish false because Bridge's remote start operation does not accept a
local worktree allocation/identity. This describes Bridge's operation, not
the remote service's unrelated internal capabilities.

This is passive metadata, not readiness, reachability, permission or a new
dispatch gate. Reads do not resolve or launch a target to establish support.
Names, aliases, selection and operation-side admission retain their existing
behavior; an unknown declaration does not hide an agent or trigger repair.

Older HTTP responses omit the field; consumers must treat missing/null as
unknown, never unsupported. Existing HTTP clients can ignore the additive
response key. Expand Bridge namespace readers before a provider starts
emitting this optional list field: older strict namespace-row constructors
do not accept unknown keys. Existing providers may continue omitting it.
No HTTP support-floor change, new handshake, automatic provider migration
or installed rollout is implied.

### Ordinary spawn-default layers

For an admitted installed Worktrees owner, Bridge now reads the canonical
`state-root --configuration --json` report through its existing qualified
peer-launch prefix (never a new PATH lookup). `configuration_context` validates
the returned exact identities and bound/unbound context. No Worktrees runtime
is imported. Ordinary `default_copilot_args`/`default_env` compose built-ins →
base then bound knowledge repository files → explicitly declared machine profile
fields → canonical plugin config beneath the owner's exact
`repository_machine_root`. Marketplace overlays retain native selection.
The repository+machine tier is cell-scoped; repository role sources retain
physical source ownership. Lists replace and environment mappings deep-merge.

Only ordinary fields participate in this composition. A valid `session_modes`
namespace may coexist in the same source document: its schema is validated,
but selection remains with the native operator/repository/service preference
reader. Its presence in a knowledge or repository+machine source does not make
it an inherited spawn-default override. Remote bindings, endpoint and installation
settings cannot be supplied by portable overrides. Pydantic validation and
preference source validation remain independent. An unavailable optional installed owner
preserves legacy native defaults; invalid present reports or explicitly
unresolved binding must not become absence. The derived roster's native
`_effective_spawn_defaults` consumer applies the machine tier before the exact
repository+machine tier and retains in-memory JSON-pointer provenance.

A minimal optional ordinary repository document is:

```yaml
default_copilot_args: []
default_env: {}
```

It supplies no endpoint, credential, model override, service activation or
installation authority. Put service/topology settings in their native owner
file rather than copying them into a portable default override.

## Human-authored service fields

All defaults/types below come from `ServiceConfig` and its nested models:

| Family | Type/default |
|---|---|
| `schema_version` | Integer `2`; `config_migrations.py` owns migration. Read-time migration is in-memory; explicit migration/writers own persistence. |
| `port`, `bind`, `db_path`, `log_level` | Integer `0` (ephemeral), string `127.0.0.1`, cell-owned `sessions.db`, string `info`. Endpoint/database ownership is not portable policy. |
| `topologies.<profile>` | Object of `TopologyProfile` fields below, default empty map. |
| `context_thresholds.warning`, `.critical` | Integers `75`, `90`. |
| `auto_handoff.enabled`, `.unwatched_only` | Booleans false/true; no automatic transfer merely by reading. |
| `timeouts.codespace_boot`, `.ssh_connect`, `.session_start`, `.session_new`, `.command`, `.session_host_ready` | Numeric seconds `300`, `120`, `240`, `1200`, `1800`, `90`. |
| `retention.enabled`, `.max_age_hours`, `.statuses`, `.vacuum`, `.vacuum_min_free_mb`, `.sweep_interval_hours` | true, numeric `168`, list `ended/failed/stopped`, true, numeric `128`, numeric `12`. Live sessions remain protected by native GC admission. |
| `worktree_discovery_interval` | Numeric seconds `0` (on-demand). |
| `agent_roster_cache_interval` | Finite numeric seconds `60`, minimum `1`; background roster rescan cadence while readers are active. |
| `agent_roster_cache_idle_interval` | Finite numeric seconds `300`; rescan cadence after 5 minutes without a roster reader; a reader that no sweep has serviced yet keeps the active cadence. A value not above `agent_roster_cache_interval` disables idle backoff. The published freshness bound stays three active intervals; a reader after it waits briefly for a fresh scan. Provider discovery is reconciled on its own age bound, not on every tick: the loop wakes in time to finish a sweep already in progress (one namespace-resolver timeout plus a 2-second margin) and a discovery pass (up to the roster watchdog timeout, 60 seconds with the defaults) before discovery would cross the freshness bound (about every 110 seconds with the defaults; every tick when the bound is shorter than that reserve). |
| `idle_shutdown_seconds` | Integer `0` (disabled). |
| `enable_credential_relay` | Boolean true; service startup, not configuration reading, owns relay activation. |
| `session_host_stale_reap_seconds` | Integer `0` (age bound disabled). |
| `graceful_cancel_settle_seconds`, `cancel_turns_on_redeploy` | Integer `45`, boolean false; restart alone remains a transport event by default. |
| `idle_reap_ttl_seconds`, `idle_reap_sweep_seconds` | Integers `600`, `120`; sweep has native 30-second floor. |
| `session_host_unexpected_reap_seconds`, `session_host_active_reap_seconds` | Integers `60`, `1800` for supported legacy Hosts; new core ACP Hosts do not expire from disconnect/status alone. Existing native child custody remains required. |
| `far_side_protocol` | Integer `1`. `2` asks for the experimental far-side Session Host v2 (registration files and an authenticated handshake) for new container and CodeSpace Host launches, including a resume that starts a new Host; it launches v1 when the far side does not offer v2. This is a development switch, not yet usable for sessions: the session's connection still attaches with the v1 protocol, which a v2 Host refuses, so the start fails and the session stays reserved with its Host recorded until the bridge can settle a v2 Host. The bridge also does not yet reattach or stop a v2 Host after an SSH drop or restart. Any other value falls back to `1` and keeps the rest of the configuration. |
| `live_stall_interrupt_after_s` | Integer `900`; nonpositive disables threshold-based interruption. |
| `session_modes` | Native `SessionModes` object; see `preference_models.py` and existing machine-config session-mode section. |
| `remote_acp`, `remote_acp_bindings`, `remote_acp_auth_sources` | Maps of target/binding/approval objects from `remote_acp_config.py`; protected remote relationship and credential-custody inputs. |
| `local_execution_space` | Native execution identity selector from `execution_identity_models.py`, not hostname or portable preference. |
| `preference_source` | `caller-settings` default or `target-settings`; protected preference-source contract inherited from `PreferencePolicyFields`. |

Topology profiles contain optional string `machines_yaml`, `agents_config`,
`source_repo`, `default_copilot_args` list (empty) and `default_env` string map
(empty). `source_repo` is a stable locator captured by adoption, not execution
identity. Repository schema contains `default_copilot_args`, `default_env`,
`remote_acp_bindings`, `session_modes`; only eligible ordinary defaults should
participate in portable composition. Native remote bindings, session preference
source authority and execution identity retain their independent validators.

Unknown service/repository model keys are ignored for forward compatibility;
known invalid session-mode, remote ACP, explicit preference-policy and
execution/topology values fail closed rather than silently resetting authority.
Empty mappings merge; lists replace, not append. Null replacement must still
satisfy the destination native field type (null is not a magic delete).

### Session-mode and remote-field ledger

`session_modes.default` is optional `acp`/`cli` (null = no preference).
`session_modes.venues` maps exactly `codespace`/`container`/`ssh`/`local` to
those modes. `session_modes.repos` maps exact case-sensitive repository selectors
to objects with their own optional `default` and `venues`. All maps default
empty; unknown keys fail. Resolution is most-specific repo+venue, repo default,
venue, default within each native owner; the native operator/repo/service
precedence remains separate from ordinary spawn-default composition.

`remote_acp_config.py` defines every remote-family object (all reject extras):

| Object | Fields/defaults |
|---|---|
| `RemoteAuth` | `source` = `git-credential` default / `injected` / `none`; required nonempty `identity`; optional `credential_source`; `resource`/`scope` empty, `scheme` = `Bearer`. Resource/scope/reference require `injected`. |
| `RemoteAcpTarget` | Required `endpoint`, `transport` (`streamable-http`/`websocket`), `auth`; pinned `profile`/`draft_commit`; `application_approvals` = `required`, `permissions` = `manual`; `timeout_seconds` = `30` (1..120), `idle_seconds` = `120` (1..3600), `rpc_timeout_seconds` = `900` (1..86400), `max_frame_bytes` = 1 MiB (1 KiB..8 MiB), `max_queue_messages` = `64` (1..256), `allow_loopback_test` = false. |
| `RemoteAcpBinding` | Required qualified `plugin`, `endpoint`, nonempty `identity`; optional `credential_source`/`project`; `resource`/`scope` empty. |
| `RemoteAuthApproval` | Required `origin`, nonempty `identity`; `resource`/`scope` empty, `scheme` = `Bearer`. |
| `RemoteAcpRequirements` (plugin declaration, not local binding) | Required transport; pinned profile/draft commit, required application approvals/manual permissions; auth requirements source `git-credential` default / `injected`, scheme `Bearer`; description string empty. No endpoint/credential/identity/command. |

Endpoint strings are bounded to 2048 characters and require a real path,
no userinfo/query/fragment; transport/auth/TLS validators remain active.
Ordinary reads cannot approve a target, change pinned experimental protocol,
grant loopback-test authority, or manufacture credential-source approval.

## Reload and protected state

`load_config` reloads per call; a running daemon and derived roster retain their
existing snapshot/cache interval contract. Native `config show`, `config
validate`, roster reads and spawn paths share the loader; changing files does
not imply a running service has reloaded. Concurrent writers use
`config_write.py` locks and compare-before-write behavior; session mode changes
are preserved or refused on conflict. The one-time idle-reaper value migration
re-reads under that lock, changes only its own setting, and records its marker
after a successful write.

`auth.yaml`, `active.json`, generation records, PID/process handles, session
host descriptors, session databases and provider/credential receipts are
generated or protected runtime state. They never become portable preferences.
`load_or_create_auth_token`, migrations, service lifecycle, profile adoption,
remote authentication and claim-producing operations remain **separate explicit
owners**, not effects granted by ordinary configuration. Never print secrets
or private local topology in provenance examples.
