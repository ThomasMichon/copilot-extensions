# Configuration reference

The executable schemas are [coordinator configuration](../src/agent_dispatch/config.py),
[registrar](../src/agent_dispatch/registrar.py),
[document expansion](../src/agent_dispatch/registrar_document.py), and
[reusable worker identities](../src/agent_dispatch/worker_identities.py).
Worked authoring examples remain in [repository issue loops](repository-issue-loop.md),
[pool instances](pool-instances.md), and [worker instances](worker-instances.md).
Do not maintain a second independently evolving registrar schema.

## Coordinator environment (not portable authority)

On Windows, `print-endpoint` and unqualified clients of a standalone application
use its selected generation's `active.json`. The process birth and the Windows
TCP listener owner must agree. An unanswered ownership question is not a reason
to try port 9847, adopt the legacy queue, or start a second coordinator.
If discovery reports a stale or conflicting owner after reboot, check the
footprint selector and the root named by the Windows startup registration.
Use `--url` only for an independently verified, explicitly chosen endpoint.
Discovery does not change receipts, registrations, or the running coordinator.

When `AGENT_DISPATCH_HOST` is unset, Windows startup and deployment bind to
loopback for mirrored WSL networking, or the specific WSL adapter address for
NAT. An explicit host still takes precedence. Source installation can replace
a coordinator left on loopback by an earlier release if its process and other
configuration match; it verifies the new coordinator at the resolved address.
Adapter discovery uses Windows IP Helper, not a PowerShell command. If the
lookup fails or times out, startup reports that failure rather than selecting
an unrelated interface.
Automatic detection verifies that the adapter's interface GUID belongs to
one of [WSL's default NAT switches](https://github.com/microsoft/WSL/blob/0629695b0169b6148a5c7213688db8305aadbc83/src/windows/common/WslCoreNetworkingSupport.h#L159-L160).
The check uses the read-only Hyper-V switch and port registry without elevation.
A matching adapter name and Hyper-V description alone are not sufficient.
A handoff measures the adapter table's age from the IP Helper read, not from
the end of switch verification.
For a custom alias, a non-default WSL NAT switch, or unavailable switch
metadata, verify the adapter's IPv4 address independently and set
`AGENT_DISPATCH_HOST` explicitly.

Optional command telemetry uses the exact local `consumer-telemetry.json`
[admission policy](consumer-telemetry-command.md), not a new environment command
override. Each approved root supplies the shared `.agent-telemetry` declaration.
Its absence preserves the existing `telemetry.json` factory/spool configuration.

| Variables (`AGENT_DISPATCH_` prefix) | Type / default |
|---|---|
| `HOST`, `PORT` | String/integer; Windows bind as described above, otherwise `127.0.0.1` / 9847 |
| `DB` | Path; installation-owned `tasks.db` |
| `TOKEN`, `CONTROL_TOKEN` | Secret string; absent; never source portable YAML |
| `CONTROL_TOKEN_COMMAND`, `SHARED_TOKEN_COMMAND`, `SHARED_CONTROL_TOKEN_COMMAND` | On-demand credential command; never fetched by unrelated configuration reads. The coordinator never fetches `CONTROL_TOKEN_COMMAND` at startup: it resolves on first use in a background fetch that no request waits on, caches only success, retries failures after a bounded backoff, and answers control requests with a retryable `503` while unavailable. When declared in the local installation's `service.env`, the master supervisor forwards only `CONTROL_TOKEN_COMMAND` strictly to entitled local relevance-enabled `emitter serve` children on Windows and Linux (never to worker lanes, schedules, webhooks, non-relevance emitters, remote targets, or external command subprocesses; macOS and other platforms without OS-backed listener ownership verification fail closed and require explicit control-command configuration) |
| `TOKEN_CACHE_TTL` | Number; 300 seconds; `0` re-runs the command on every use. Client-side reuse of a successful `*_TOKEN_COMMAND` / `PRODUCER_CAPABILITY_COMMAND` result, in process memory only; failures are never cached, and a coordinator `401`/`403` evicts the credentials the rejected request carried |
| `GC_INTERVAL` | Number; 60 seconds; 0 disables; canonical name |
| `SWEEP_INTERVAL` | Deprecated alias; used only when `GC_INTERVAL` absent/empty |
| `ORPHAN_GRACE` | Number; 86400 seconds |
| `HANDOFF_FALLBACK` | Truthy `1/true/yes/on`; false by default; independent launch authority remains required |
| `HANDOFF_FALLBACK_GRACE` | Number; 3600 seconds |
| `URL`, `SHARED_URL` | URL; native local discovery / absent shared |
| `SHARED_TOKEN`, `SHARED_CONTROL_TOKEN` | Secret string; absent; independent shared authority |
| `TASK_AUTHORITY` | `central` / `local`; unset retains native routing; no cross-queue fallback for explicit authority |
| `RELATIONSHIP_ADMISSION`, `RELATIONSHIP_AUTHORITY` | Trusted `module:factory` and explicit `local` / `central` queue authority, or native `local-ordinary` with `local`; both absent by default |
| `PRODUCER_CAPABILITY`, `PRODUCER_CAPABILITY_COMMAND` | Capability/fetch selector; invocation-owned, never portable authority |
| `NO_AUTOSTART` | Any nonempty value disables lazy start |
| `RUN_DIR`, `ROUTING_DIR`, `ENDPOINT`, `OVERRIDES` | Owner runtime/discovery paths/selectors; native defaults; not preference tiers |
| `WSL_WINDOWS_CLIENT` | Truthy opt-in; false; otherwise each execution environment owns its coordinator |
| `REGISTRAR_DIR` | Path; installation-owned `registrar` directory |

Explicit CLI/environment selection remains outside composition. No config read
starts the coordinator, fetches a token, activates producer scope or grants
network bind permission. Wildcard bind still requires token admission.

### Windows coordinator control credential from Vault

Use the [Windows Vault command example](examples/windows-vault-control.env.example)
in the selected coordinator installation's `service.env`. It invokes the
installer-owned, per-user `agent-vault.ps1` launcher through an absolute
Windows PowerShell executable. This keeps the command independent of the
coordinator's `PATH` and lets Vault select its installed runtime on each
invocation. Do not copy a resolved `versions/<slot>/.../python.exe` path into
service configuration: a later Vault update can retire that slot while
ordinary Dispatch reads continue to succeed.

`-ExecutionPolicy RemoteSigned` is scoped to the helper's PowerShell process
and lets it load the locally generated launcher without changing machine or
user settings. It does not override Group Policy; stop if the selected
service user's effective policy refuses the launcher.

1. As the native coordinator's service user, verify that the two executable
   paths in the example resolve to the intended Windows PowerShell executable
   and installed Vault launcher. Run the same launcher prefix with
   `invocation-contract --json` in place of `get ...` and require
   `credential-read-require-running-v1`. This checks the selected CLI, not a
   credential or the service's running configuration.
2. In an approved configuration change, replace the one control-command
   assignment with the example, substituting the existing approved full Vault
   entry path. Keep the quotes around each path or operand, not around the
   whole command. The command is split into arguments, not evaluated as a
   shell expression; use the forward slashes shown to preserve Windows paths
   through that parser. Keep `--require-running` and omit `--prompt` so the
   read does not start a Vault service or ask to unlock it. Do not print the
   output of `get`, persist its value in `service.env`, or substitute a worker
   or data bearer for control authority. A direct `CONTROL_TOKEN` still takes
   precedence if explicitly configured.
3. A running coordinator captures the command at process initialization. Its
   backoff can recover a temporary failure of that **same** command, but
   editing `service.env` does not reload the command into the incumbent.
   There is no supported same-process adoption for changing it. Stage the
   edit and activate it only with the installation owner's approved
   coordinator lifecycle operation. A guarded generation replacement is a
   cutover, not a no-restart reload. A reconciliation that reports `reused`
   leaves the incumbent's command in place. Keep the prior configuration
   under the same access controls and confirm that the intended generation is
   serving before treating the edit as applied. Running supervisor-managed
   relevance emitters also keep their launch-time forwarded command until the
   supervisor relaunches them; after the coordinator cutover succeeds, restart
   the installation's supervisor (or relaunch the affected relevance emitter
   registrations) so emitters pick up the updated command before their next
   relevance tick.
4. From an independently authorized control client for that same coordinator,
   run `agent-dispatch control-readiness`. Require `ready: true` and
   `authorized: true` before retrying any protected operation. A cold helper
   fetch can briefly return a retryable `server_control_unavailable`; use
   readiness and the owner diagnostics, not the protected operation itself,
   to check recovery. General `/health` is not proof of control authority.
   If readiness remains unavailable, keep the protected state in place.

### Native local standing admission

With both relationship selectors absent, ordinary coordinator construction
supplies native local standing admission. It is assembled on demand, without
a user factory or another enable flag; construction does not discover sources,
start siblings, reserve a task or launch an agent. The finite-task relationship
writer and authority remain unset, preserving ordinary finite claims and pools.
Attachment capability describes the available assembly, not current readiness
of a particular workspace or sibling.

An explicit standing reservation must match one enabled declaration from a
complete trusted registrar source. The actual host must match the workspace.
The assembly checks the original queue event, selected Worktrees CLI and actual
resident, exact workspace incarnation and Bridge's original keyed writer
journal. Missing/changed participants, unqualified historical agents and
unsupported siblings retain the original request rather than receiving
permissive callbacks or a replacement worker.

For acceptance, `materialization_ref` is a file path relative to the trusted
source root. Absolute, traversing and root-escaping paths refuse. The current
enabled `agent-roles` payload supplies its existing materialization inspector;
host-local `OVERRIDES` policy and native head/conclusion checks remain mandatory.
The original native journal identity is retained on the assignment event, not
in a second registry. Source withdrawal closes new admission, but cancellation
and exact-conclusion release still settle through those original owners.

### Native local ordinary admission

Selecting `RELATIONSHIP_ADMISSION=local-ordinary` and
`RELATIONSHIP_AUTHORITY=local` assembles admission inside the existing queue
owner, on demand. Startup neither probes siblings nor enables pool allocation.
Host resolution shares ordinary startup's strict installed-binding-first
owner, so a coordinator's neutral runtime directory needs no project discovery
when its durable binding is available. Unreadable or mismatched bindings never
fall back to a matching project or ambient machine variable.
This scope governs new `ordinary-bridge` reservations only; ordinary manual
claims, CLI-driver pools and the native standing assembly keep their existing
behavior. Health's version-1 `task_relationships` object reports the additive
`scope: "local-ordinary"`; `enabled` describes available integration, not the
readiness of any participant. Alternate global factories report `scope: "all"`.

Before each relationship operation the assembly rechecks the exact original
queue request and reservation, actual execution/creation machine, created
workspace ownership, creation key and retained writer requirement. The exact
Worktrees record must match the original allocation stamp and incarnation,
with exact indexed `session_ids`, no opaque/alternate execution binding and no
additional native participant. A null head never identifies a yielded session;
the original native must still be the sole indexed identity. Missing identity
projection from an older Worktrees provider refuses without falling back to a
count. The owner's null/default-managed checkout representation is accepted;
explicit unmanaged checkouts refuse. Carried/targeted workspaces, uncaptured natives
and historical requests without the original evidence refuse; current labels
or an idle process list cannot retrofit them.

The existing selected Worktrees adapter qualifies its retained executing CLI
and the authenticated resident without fallback. Independent callbacks qualify
Bridge's current keyed-creation support before a native exists, or its original
native's retained writer journal afterward. A compatible CLI, resident and
original Bridge writer may use different build generations; each must establish
its own preservation support. The original requirement is never rewritten from
Bridge's newer default selection. No callback reserves, resumes, abandons,
finalizes or releases a native.

Both selectors remain absent by default. A prior coordinator does not understand
the new local selector and refuses startup rather than silently enabling weaker
admission; remove the selection only after reconciling its original governed
requests through capable owners. Source/transport controls do not establish an
installed cohort, native qualification or deployment authority.

### Explicit alternate relationship admission

The ordinary `serve` construction accepts an explicitly configured, trusted
zero-argument admission factory. It must return
`agent_dispatch.assignment_admission.RelationshipAdmission` with both
`admit_workspace(workspace, writer_identity)` and
`admit_request(workspace, writer_identity, original_request)`. The coordinator
constructs the existing selected Worktrees adapter, retaining its command and
reobserving the actual resident before each relationship call. The queue keeps
its independent durable request/prepared-reservation checks and post-I/O CAS.
The configured queue authority is separate from the client's `TASK_AUTHORITY`
routing default; it must name the actual original queue.

This is executable local service configuration, not portable registrar content,
a task-supplied receipt or a public API that accepts factories. Configuration
reads do not import the factory; only coordinator construction does. Incomplete
selection, a bad factory, unavailable selected writer or construction failure
refuses startup before socket/routing publication, without a legacy/no-writer
fallback. The ordinary `serve` CLI forwards both selectors unchanged.
With both selectors absent, the native standing assembly above is used; it
does not opt finite tasks into governed relationship allocation.
Source startup's configuration identity includes both selectors, so it cannot
adopt a same-build incumbent with a different admission selection.

An explicitly selected factory replaces the native standing assembly. Its actual
callbacks must independently qualify the original workspace, Bridge's future
keyed creation or original continuation journal, and every participating ledger
writer. Missing, changed or unaccounted participants must refuse before effects.
An installed CLI/resident observation alone does not close that cohort.
The factory does not enable pool allocation, invent an ordinary writer
requirement, retrofit a historical agent or replace the existing custody owners.
Ordinary running acceptance remains separate from installing this source
capability; do not install a no-op callback to get past an unavailable owner.

## Human-authored registrar and identity sources

Canonical repository directories are
`.copilot-extensions/agent-dispatch/{registrar,identities}`, with
`.agent-dispatch/{registrar,identities}` legacy fallback and explicit
`marketplaces/<marketplace-id>/{registrar,identities}` overlay.
Registrar files are YAML (`.yaml`, `.yml`) or JSON; identity files are
`<name>.identity.md` with YAML frontmatter and a nonempty Markdown body.
Packaged identities are builtin reusable configuration, not generated state.
Machine-wide authored documents use `<runtime>/config/{registrar,identities}`;
they are separate from pointer registries and active instance envelopes.
The owner-resolved `repository_machine_root` uses native canonical/legacy
surfaces. Without a separate root, explicit local companions are
`.copilot-extensions/agent-dispatch/{registrar.local,identities.local}`.

Ordinary configuration precedence is defaults → selected base repository →
bound knowledge graft → machine → exact repository+machine. Qualified
repository/logical-machine/installation-cell context comes from the Worktrees
owner, not pointer names, hostnames or filter dimensions. Explicit unresolved
binding is an error. Human-authored identities and reusable worker profiles
participate; registration indexes, coordinator DB rows, active user-instance
envelopes and installed-generation receipts do not.
`AGENT_CONFIGURATION_CONTEXT` is the native launcher's version-1 read-data
projection, not a grant. Namespaced lookup uses the existing ready-only
same-cell boundary; optional legacy owner absence retains native local/
packaged defaults without a PATH, provisioning or service-start fallback.
Caller qualification precedes delivered-report parsing. A genuinely absent
same-cell Worktrees peer, or its recognized older `--configuration` option
rejection, retains native files/defaults. Wrong-cell reports, explicit binding
refusals and ambiguous readiness/read errors still block rather than degrading
to defaults.

Native strict unknown-key rejection stays in force. Mappings merge deeply,
lists/null/scalars replace atomically; `extends` retains the existing native
recipe reference, alias, supplier-path and execution-admission contracts.
Only ordinary `supervised-lane` fields merge across authored lane documents.
Recipe/resource kinds and documents with `extends` remain atomic whole native
documents, preserving supplier and admission semantics; identity rules are
likewise atomic native Markdown documents rather than a capability-map merge.
Reading/discovery is not registration or activation. Cross-source duplicate
registration custody and supervisor scan authority remain native vetoes.

## Registrar fields

Optional fields use native defaults below. `name` is required nonempty string.
Nested executable `spec` schemas are owned by the corresponding kind's parser:
follow [issue-loop reference](repository-issue-loop.md), [reviewer-loop reference](repository-issue-loop-adoption.md),
and [worker configuration reference](worker-instances.md), not generic coercion.

| Fields | Type / default |
|---|---|
| `name`, `title`, `description`, `owner` | String; name required; others optional presentation/provenance |
| `labels`, `repos` | String list empty / string `all` or one lane |
| `concurrency`, `max_active_processes` | Positive integer; 1; aliases must agree when both present |
| `priority` | Integer; 0; only worker pools may set it |
| `interval`, `reactive_interval` | Numbers; 30 / 2 seconds; minimum 1 / 0.1 |
| `verify_timeout` | Integer; 0 |
| `max_attempts`, `label_max_attempts` | Integer 3 / label→integer map empty; minimum 0 |
| `heartbeat`, `reactive` | Strict booleans; true / false; native parser currently normalizes reactive scheduling off |
| `body.type`, `body.agent`, `body.charter` | `headless`/`embody` (headless); `task-worker`; string/null charter |
| `body.headless_labels`, `.cli_labels`, `.disposable_cli_labels`, `.idle_nudge_exempt_labels`, `.steering_disallowed_labels` | String lists; empty; native incompatible-body/charter checks |
| `body.no_pair` | Boolean false; rejected with fleet |
| `fleet.pool`, `.origin`, `.headless` | String list empty / string-null / boolean false |
| `fleet.placement_provider` | Mapping `{name, hosts}` / null; `hosts` must be a non-empty, duplicate-free subset of `fleet.pool`; the provider argv and timeout come only from the supervisor host's trusted config (see [placement ordering](spawn-supervisor.md#optional-placement-ordering-fleetplacement_provider)) |
| `filters.permit`, `.reject` | Dimension→string-list mappings; dimensions `repo`, `machine`, `env`, `role`, `worktree`, `task-type`, `capabilities`. A supervised lane excludes tasks carrying any label in `filters.reject.task-type` (passed to `supervise` as `--reject-label`) from fresh claims, while still recovering, reconciling, resuming retained active attachments, and draining cleanups for work that the same supervisor already owned before a restart added the reject label |
| `evaluator` | String/null; null; native evaluator reference and kind-owned schema |
| `runtime_generation`, `transition_group` | String/null; only attributed plugin-companion declarations may set these |
| `kind`, `spec` | Native kind (`supervised-lane` default) and mapping (empty); kind-specific schema and authority checks |
| `extends` | Native recipe reference(s); document expander owns inheritance, loops and supplier provenance |

Filter alias `task_type` normalizes to `task-type`; capabilities match as sets
and scalar dimensions by membership. A machine filter is *not* the configuration
machine tier. Null clearing is allowed only where the native field accepts it;
required name/body/rules cannot be null. Unknown nested keys refuse.

Identity frontmatter requires `name: <nonempty string>`; `description` is string,
default empty; body rules are required nonempty Markdown. Rules and descriptions
are reusable configuration, not transport/worktree identity or grants.
The native identity parser ignores other frontmatter metadata; registrar
strict unknown-key rejection does not change that Markdown contract.
Native introspection and runtime must share candidate selection. Relative
recipe/script/identity paths retain the defining supplier, not final execution
cwd. No loaded source acquires repository execution authority.

Reads are live; supervisor reconciliation and explicit managed activation own
effects and reload timing. Portable documents exclude secrets, tokens, queue
state, pointers/indexes, overrides, endpoints, active worker instances, claim
receipts and installed runtime generations. Migration/relocation uses existing
owner commands only, never a read-time rewrite.
## Windows installation controls

The optional installation-root `installation.json` separates scheduling
(`preserve`, `enabled`, `absent`) from coordinator/supervisor start intent.
See [Windows scheduling and readiness](windows-scheduling.md) for its bounded
schema, task-only retirement and downlevel support limits.
