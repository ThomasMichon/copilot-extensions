# Agent Bridge -- Machine Configuration

See [configuration.md](configuration.md) for the service schema, ordinary
spawn-default layering, source provenance and protected runtime distinctions.

This guide covers the optional machine topology that agent-bridge uses to
discover and connect to named machine/repo agents. The bridge itself is
standalone: provider namespaces from `~/.agent-bridge/providers.d/` and explicit
local agents can work without a `machines.yaml`; explicit local agents only need
a minimal profile that points at an `agents_config` file.

Agent-bridge and agent-worktrees both consume **the same `machines.yaml`
file** -- agent-worktrees uses it for terminal profiles and SSH sessions;
agent-bridge uses it for agent subprocess spawning and SSH transport.

Named-machine parsing, identity matching and local-host checks are shared through
`machine-transport`. Bridge retains its profile/path discovery, SSH-environment
selection, authentication hooks and ACP launch protocol.

## Live-session execution naming

The extension reads its session binding for worktree/project association only.
Saved `machine` fields never determine registration. Before each registration,
including heartbeats, it observes its own hostname and execution substrate and
queries the authenticated `GET /api/v1/execution-context` endpoint.

The query takes `hostname` and `environment` (`windows`, `wsl` or `linux`).
A successful response declares `schema: agent-bridge.execution-context/v1`
and a `context` containing the reporter's observations plus the shared
resolver's `machine`, `execution_machine` and optional `customization_key`.
This is naming information, not permission to allocate or mutate a worktree.
Known container roots remain Linux even when their host kernel is WSL.
Root overlay/fuse-overlayfs mount evidence covers private cgroup namespaces
that expose only `0::/` and carry no Docker/Podman marker. An ambiguous private
root on a WSL kernel remains unresolved without additional WSL interop evidence.

The provider reads the configured profiles' machine files on every lookup
and uses `machine-transport.resolve_local_execution_context`. No cached roster
or worktree stamp can hide a configuration rename. Missing optional topology
uses the shared standalone hostname/guest naming semantics; missing, invalid,
ambiguous or conflicting configured topology returns HTTP 503. An unresolved
current lookup clears advertised worktree targeting instead of retaining a
previous machine name. Binding association and process-incarnation protections
remain independent.

Profiles can declare the same machine with different display text, readiness,
capabilities or SSH connection settings. Those differences do not change reporter
naming. Duplicate declarations must still agree on the machine key, hostname,
alias, execution platform, physical family, compatibility aliases and SSH
environment names/aliases. Profile order does not affect that comparison.
After naming recovers, the next normal heartbeat restores targeting from the
retained worktree/project association; no registry rewrite or restart is needed.

An explicit configured hostname cannot be overridden by a matching logical
key, alias or another platform's physical-family association. Legacy native/WSL
profiles without SSH aliases remain valid naming declarations; this adapter
does not invent a shared SSH alias for them.

On an in-process session-ID rollover, registration first refreshes the last
successfully registered predecessor using the same fresh metadata snapshot as
the successor. Existing PID/start-time checks still apply to both writes.
Unknown naming or a failed predecessor refresh defers the successor rather
than stranding its alias/CLI reservation; a foreign incarnation is never
refreshed or later deregistered as this process's row.

This additive endpoint supports new callers against current providers and
leaves older registration callers unchanged. Only HTTP 404 from an older
provider permits the existing asynchronous `agent-worktrees get machine`
fallback. HTTP errors, malformed declarations or mismatched reporter
observations do not downgrade to cached naming. Provider rollback follows
that same 404 path; the legacy adapter remains supported with no retirement
scheduled. Current-provider heartbeats do not spawn the Worktrees CLI for
machine naming. Native composed latency remains a separate measurement from
the deterministic no-spawn and fresh-configuration regressions.
On a WSL kernel, execution roots identified only by the additional mount
evidence do not use the older CLI fallback, whose substrate classifier may not
recognize them.
They remain unresolved against an older provider rather than advertise its
potentially incorrect WSL name.
Native Linux overlay roots retain the safe older-provider fallback.

## Overview

Agent-bridge topology is configured via **profiles** in
`~/.agent-bridge/config.yaml`. A derived-roster profile points to a
`machines.yaml` in your project repo, from which agent-bridge derives machine ×
repo × environment agents; a legacy local-only profile may instead point only at
an explicit `agents_config` file:

| File | Purpose |
|------|---------|
| `machines.yaml` | Machine inventory (SSH environments, readiness, roles, descriptions, and capabilities) **plus** `control_plane.project`. agent-bridge derives one control-plane agent per (machine, SSH environment), and `<repo>@<machine>` agents from each repo's `.agent-worktrees/related.yaml`. |
| `acp-agents.json` | **Deprecated.** Hand-authored agent list. Still honored if a profile sets `agents_config` (explicit entries win over derived ones), but no longer required — the roster is derived from topology. |

For a bare machine target, a managed caller's published worktree owner reference
supplies the preferred project before a CWD lookup. Durable owner references
do not need a session suffix; when a qualifier is present it must match the
validated current caller session.
Thus a parent harness can dispatch into its own worktrees even when its
knowledge companion owns the topology or a helper runs from the knowledge
checkout. A declared owner reference that is stale, malformed, empty, or lacks
a valid session identity refuses implicit project selection with an actionable rebind diagnostic;
it never silently falls back to the knowledge checkout. With no declared owner,
ordinary unmanaged CWD/default resolution remains available.
Explicit `--project` and `<repo>@<venue>` targets retain precedence; unmanaged
callers keep CWD/default resolution. This selects a project, not allocation
authority: knowledge-only restrictions and cross-space claim gates still apply.

Session startup derives that preference only for bare derived machine targets.
Repository-qualified targets, namespaced providers, and named non-machine agents
do not consume it and therefore do not evaluate managed-owner preference metadata.
This preserves explicit-target precedence without weakening allocation checks.
The start path reuses the existing roster snapshot rather than performing a
second lookup. A failed roster read is reported as degraded and direct
namespace/qualified resolution remains available; it is not reported as an
empty authoritative catalog.

Force takeover/restart prepares the applicable preference and target
classification before ending the existing session. Invalid consuming-machine
context leaves that session intact; a known non-machine restart skips irrelevant
owner preference checks. The target-bound prepared result is reused during
startup, with no roster lookup or sender revalidation after termination.

### SSH profile authority

For named-machine ACP connections, remote carriers, worktree discovery and
session reads, Bridge selects the declared SSH alias and leaves connection
identity to its existing OpenSSH profile. `HostName`, `User`, `Port`,
`IdentityFile`, proxy configuration and host-key settings come from that profile.
Topology `ssh.environments[].user` / `port` and legacy agent `ssh_user` metadata
do not override it, including an explicit topology port or the default port 22.
Change the SSH profile itself when its connection settings need to change.

Bridge's noninteractive/protocol options and explicit application-authentication
forwarding remain in effect. Provider-returned connection configurations retain
their separate provider contract; this rule does not rewrite those configurations
or generate, edit or repair SSH profiles.

## Quick Setup

### Auto-adopt from a repo

```bash
agent-bridge config adopt --repo /path/to/repo --profile my-project
```

Adoption writes the user-level bridge profile; it does not edit the repository.
Create or change `machines.yaml` and other repo-owned topology in a worktree,
publish it through the repository's contribution flow, and deploy/sync the
canonical checkout before adopting that state on a machine.

This searches for `machines.yaml` at conventional paths and creates a topology
profile. The agent roster is derived from it (plus `.agent-worktrees/related.yaml`
and local repo registry data when available). A legacy `acp-agents.json` is **not
auto-discovered** anymore; pass `--agents-config` explicitly if you need that
deprecated override.

When `/path/to/repo` is a linked Git worktree, adoption resolves its common Git
directory and persists the stable anchor checkout's `machines.yaml`. Removing
the temporary worktree therefore does not strand an in-repo auto-discovered
topology path. A stateless harness with no local topology may instead inherit
`machines.yaml` from its bound knowledge/state root; that external path is
stored as resolved. An explicit `--machines-yaml` or `--agents-config` path is
also never remapped. If any external or explicit path points at a disposable
worktree, removing that worktree strands the profile and `config validate`
reports the missing file.

`config adopt` replaces the named topology profile. Before using it as repair,
back up the profile stanza in `~/.agent-bridge/config.yaml`, including any
`default_copilot_args` and `default_env`, then restore those spawn defaults
after re-adoption.

### Paired harness and knowledge repositories

An adopter that separates executable agency from companion knowledge declares
both roles together:

```yaml
control_plane:
  project: example-harness
  harness: example-harness
  knowledge: example-knowledge
```

`harness` is the machine-agent launch project. `knowledge` is companion state,
not a second agent target. `project` is the matching scalar compatibility
projection for older daemons; it must equal `harness`. Do not put an object or
tuple into `project`: older readers convert that value into a project string.
New readers reject incomplete roles, malformed names and conflicting projections
instead of falling back to a different executable repository.

Legacy `control_plane: example-control` and
`control_plane: {project: example-control}` remain self-hosted declarations.
They do not imply a knowledge companion. A pair without `project` is readable
by a new consumer but is explicitly not reported legacy-compatible.

Topology adoption only projects the Bridge profile. It does not establish the
machine-local knowledge binding, register or clone repositories, or install
another plugin. For paired first-touch setup, use the optional
`harness-knowledge` binding owner and its `--control-plane <machines.yaml>`
front door, with the exact native Worktrees command. Its native read-only
`knowledge control-plane --path <machines.yaml> --json` reader works before a
machine-local harness configuration exists. Canonical registrations and the
normal binding writer still own path/account validation and local state.
An unsupported old binding reader is an explicit setup gate, not evidence that
ignored knowledge metadata was applied.

For outreach, select existing matching agents in the caller's own harness
unless explicitly directed to a qualified repository target. Preserve those
explicit targets. The declared pair supplies the selected setup/default
relationship; it does not replace caller/parent routing under #6300 or grant
knowledge-repository dispatch.

### Verify

```bash
agent-bridge config show       # show config with resolved paths
agent-bridge config validate   # check file existence and structure
agent-bridge machines          # list machines for the cwd project
agent-bridge agents            # list agents for the cwd project
agent-bridge --project my-project agents
agent-bridge agents --all-projects
```

Inside an adopted project, `agents` and `machines` use that CWD project by
default. Top-level `--project` selects another project without changing
directories; `--all-projects` restores the fleet-wide catalog. From a neutral
directory where no project resolves, the fleet-wide catalog remains the
default. Bare `--json` listing is also fleet-wide for machine-consumer
compatibility; pair `--json` with explicit `--project` when structured output
must be filtered.

---

## machines.yaml Format

### Independent registered execution spaces

Opt-in entries use their registry key as the execution-space identity:

```yaml
machines:
  workstation-windows:
    execution_platform: windows
    physical_host: workstation
    ssh:
      ready: true
      environments:
        - name: windows
          alias: workstation-windows-ssh
          shell: pwsh
  workstation-wsl:
    execution_platform: wsl
    physical_host: workstation
    ssh:
      ready: true
      environments:
        - name: wsl
          alias: workstation-wsl-ssh
          shell: bash
```

Each space owns its project/worktree registrations and settings independently.
`physical_host` is grouping metadata only. Target selection uses the registered
space key, not that group or the transport alias. Derived agent names preserve
the registered keys, including the native Windows entry.

Bridge startup does not require a source repository, a configured source-project
machine binding, or Worktrees' `get execution-identity` reader. It matches the
current hostname against the adopted topology and filters by the actual runtime
platform, keeping native Windows, WSL and Linux spaces distinct. When the OS
reports a DNS-qualified or mDNS hostname (for example `box.local`) that matches
nothing, its first label (`box`) is tried as a fallback; a full-name match always
wins, and the fallback never claims an entry whose explicit `hostname` names a
different host. No match leaves
the daemon without a local machine selection; named remote targets remain
available. Ambiguous matches are reported rather than choosing an arbitrary
space. Automatic discovery considers all same-platform host-family candidates,
even when one registered key exactly matches the observed hostname. A host
registered only for another platform remains remote-only, including when
adopted profiles list native and guest spaces separately.
The combined inventory supplies one in-memory local selection reused for each
profile and discovery/coverage pass; no derived selector is persisted. Unrelated
scoped remotes do not change a selected unscoped host's legacy local transport.
Scoped discovery never uses SSH/selection aliases as OS-hostname evidence, and
an explicit different hostname is not overridden by a matching key or group label.
Scoped remote-only selections retain no loopback route during same-platform
runtime handoff, including legacy-projected spaces.

An optional `local_execution_space` in the Bridge service configuration selects
a canonical registered key explicitly, for example when several same-platform
spaces share one hostname. That key must exist in the combined topology, select
a registered space in a scoped topology, and match the daemon's actual platform.
Invalid selectors fail explicitly. Detection never writes a selector or changes
project configuration, and adopted `source_repo` metadata does not impose an
identity prerequisite.

This is discovery and transport locality, not workspace mutation authority.
Receiving owners retain their existing project, execution-space, session and
resource ownership checks. Removing the startup prerequisite does not authorize
cross-environment allocation, takeover or replay.
Local-agent/provider-only configurations with no machine inventory do not select
an execution space at all: a residual legacy selector is inert in that mode,
and no registered-space authority is inferred from it.
An optional Worktrees installation that has not registered the source project
or cannot offer the versioned binding does not supersede an existing valid
standalone selector. A compatible machine-authority refusal is an error, never
a legacy fallback.
Keys cannot contain whitespace, path separators or reference delimiters, and
must be unique without regard to case.

The key remains the first component of qualified ownership references; no
reference syntax or existing record is automatically rewritten. After opting in, ambiguous legacy owned mutations and cross-space local ledger
writes fail closed. Registries without explicit execution-space declarations
retain their legacy lifecycle behavior; physical-host matching still cannot
make two distinct registered keys local to one another.
Cross-space owned creation remains blocked before source fetch/allocation:
this identity support does not introduce reservations, allocation receipts,
cross-registry ledger copying or worker-creation authority.

`machines.yaml` defines the machines in your infrastructure under a
top-level `machines:` key. Each machine has a unique key and nested
metadata including SSH environments.

```yaml
machines:
  my-workstation:
    display_name: My Workstation
    environment: "Windows 11 Pro"
    role: development
    description: General-purpose interactive development host.
    capabilities:
      - local builds
      - integration tests
    ssh:
      ready: true
      ip: "192.168.1.100"           # optional, for reference only
      environments:
        - name: windows
          alias: my-workstation      # must match ~/.ssh/config alias
          port: 2222
          user: jsmith
          shell: pwsh
        - name: wsl
          alias: my-workstation-wsl
          port: 22
          user: jsmith
          shell: bash

  build-server:
    display_name: Build Server
    environment: "Ubuntu 24.04"
    role: build
    description: Dedicated host for unattended build workloads.
    capabilities: [large builds, package creation]
    ssh:
      ready: true
      environments:
        - name: linux
          alias: build-srv           # must match ~/.ssh/config alias
          port: 22
          user: deploy
          shell: bash
```

### Machine Fields

| Field | Required | Description |
|-------|----------|-------------|
| `display_name` | No | Human-readable name (defaults to machine key) |
| `alias` | No | Friendly machine identity; distinct from an environment's SSH alias |
| `hostname` | No | Real OS hostname when it differs from the registry key |
| `environment` | No | OS/platform description (e.g., "Windows 11 Pro") |
| `role` | No | Stable, terse classification token used by automation and compact displays |
| `description` | No | Human-readable purpose. Whitespace-only or missing values normalize to an empty string. |
| `capabilities` | No | Ordered list of broad capability labels. Values are trimmed; empty and exact duplicate values are removed. |
| `field_terminal` | No | Boolean -- marks roaming/field machines |
| `ssh.ready` | **Yes** | Whether SSH is configured and reachable |
| `ssh.ip` | No | IP address (reference only, not used for connections) |
| `ssh.environments` | **Yes** | List of SSH environments (see below) |

`role`, `description`, and `capabilities` are intentionally distinct. Keep
`role` short and stable (for example, `development` or `build`), use
`description` to explain what the machine is for, and use `capabilities` for
coarse discovery hints that distinguish otherwise similar machines. These are
static topology breadcrumbs, not snapshots of current load, reachability, or
installed software.

### SSH Environment Fields

Each machine has one or more SSH environments (e.g., Windows native +
WSL on the same host):

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Environment identifier (`windows`, `wsl`, `linux`) |
| `alias` | Yes | SSH alias from `~/.ssh/config` -- used for connections |
| `port` | No | SSH port (default: `22`) |
| `user` | No | SSH username |
| `shell` | No | Remote shell (`bash`, `pwsh`, `sh`, `zsh`) -- default: `bash` |

Static agent `host` values match registry keys, machine aliases, hostnames and
display names case-insensitively. SSH aliases also match case-insensitively and
bind the specific environment they name; a conflicting explicit
`ssh_environment` is an error. Exact registry keys retain precedence.
Ambiguous identities or SSH aliases fail rather than selecting another machine
silently. Use a unique registry key to disambiguate.

Without an explicit or alias-bound environment, Bridge retains its preference
for `wsl`, then `linux`, then the first available environment; non-binstub
spawning additionally requires a supported POSIX shell. A known local machine
spawns directly only when the selected environment is the current platform, so
Windows and WSL on the same machine are not collapsed into one execution venue.
Legacy missing SSH aliases still default to the machine key, missing shells to
`bash`; explicit empty values are not rewritten.

Remote Bridge operations require a unique SSH-environment alias whenever a
machine has multiple environments. A machine key, alias or hostname does not
choose an environment implicitly, regardless of casing; exact SSH aliases are
matched case-insensitively. Static agents retain the defaults above, and local
registry coverage uses the same selected environment as actual spawning.
Remote APIs return `400 ambiguous_host` for configured ambiguous identities or
SSH aliases, distinct from `404 host_not_found` for an unknown host.

### SSH Alias Convention

The `alias` field must match an entry in `~/.ssh/config`. Agent-bridge
uses `ssh <alias>` to connect, so the alias must resolve to the correct
host, user, port, and key. Common convention:

- **Bare name** (e.g., `my-workstation`) = Windows native SSH (port 2222)
- **`-wsl` suffix** (e.g., `my-workstation-wsl`) = WSL SSH (port 22)
- **Single-OS machines** use the bare name only

### Auth Hooks

Machines can also declare an optional `auth` block. `auth.hooks` is a
per-machine array of auth hook definitions shared by all agents that run
on that machine.

Each hook declares SSH connection wiring that agent-bridge applies when
spawning remote agents:

- **Reverse port forwards** from `local_port` to `remote_port`
- **Environment variables** exported from the `env` map

This is how shared auth services such as the credential relay are made
available to remote agents. The relay server runs automatically as part
of agent-bridge, so hooks only describe how to forward it over SSH.

> **The `git-credential-relay` port is sourced from the live relay.** For the
> hook named `git-credential-relay`, agent-bridge overrides the declared
> `local_port`/`remote_port` and `LC_GIT_CREDENTIAL_RELAY` with the port the
> daemon's credential relay is **actually bound to** at spawn time. The declared
> port is only a fallback (used when no live port is available — neither hosted
> nor discovered). So the port need not be hardcoded here — a machine may omit
> the hook entirely and the forward + env are synthesized from the live port
> automatically. A **sibling/elevated sub-daemon** that reuses the primary's
> relay (and so hosts none itself) discovers the primary's live port from a file
> the primary publishes to its config dir, so it too forwards the correct port.

| Field | Required | Description |
|-------|----------|-------------|
| `name` | Yes | Hook identifier for diagnostics and future extensibility |
| `local_port` | Yes | Local listening port on the machine running agent-bridge |
| `remote_port` | Yes | Remote port exposed to the SSH session |
| `env` | No | Environment variables exported for the remote process |

Example:

```yaml
machines:
  my-workstation:
    ssh:
      ready: true
      environments:
        - name: windows
          alias: my-workstation
          shell: pwsh
    auth:
      hooks:
        - name: git-credential-relay
          local_port: 9857
          remote_port: 9857
          env:
            LC_GIT_CREDENTIAL_RELAY: "9857"
```

In this example, agent-bridge adds an SSH `-R` reverse port forward for
`127.0.0.1:<relay-port>` and exports `LC_GIT_CREDENTIAL_RELAY=<relay-port>` for
the remote agent process, where `<relay-port>` is the daemon's live relay port
(the declared `9857` is the fallback).

> **A hosted SSH session owns its forwards.** The SSH client of an ACP session
> runs under a Session Host and outlives the bridge's own SSH connection, so it
> cannot share that connection's listeners. The connection keeps each hook's
> declared `remote_port` (bridge-side preparation such as worktree resolution
> uses it); the session's client forwards every live hook on a per-session
> remote port of its own (chosen from 20000-32767) and rewrites each `env`
> value equal to the declared `remote_port` to name that port — so the remote
> agent above sees `LC_GIT_CREDENTIAL_RELAY=<session-port>`. A live hook whose
> `env` names no port cannot tell the remote side where its listener is, so a
> hosted SSH session refuses it (stage `TARGET_AUTH_ENV`) instead of launching
> without the forward. Forwards declared in the SSH profile itself
> (`RemoteForward`/`LocalForward`/`DynamicForward`) keep their usual
> best-effort meaning: the client binds them as configured but neither owns
> nor guarantees them, and on POSIX the bridge's own connection usually holds
> them already, so the client's duplicate bind is only an SSH warning. A
> profile `RemoteForward` on one of the session's far-side ports, or a profile
> that clears all forwarding, is refused. Without profile forwards a session forward that
> cannot bind ends the client at launch; beside profile forwards it surfaces
> later, typically as a failed credential request.

### File Locations

`config adopt` searches these paths (first match wins):

1. `{repo}/machines.yaml`
2. `{repo}/.agent-worktrees/machines.yaml`
3. `{repo}/config/machines.yaml`
4. `{repo}/.github/machines.yaml`

---

## Derived Roster (machines × repos × environments)

By default agent-bridge **derives** its agent roster from committed topology —
no hand-authored agent list. Two sources:

1. **`machines.yaml` `control_plane.project`** → one **control-plane agent per
   (machine, SSH environment)**, named by the machine's short `display_name`
   (`windows`/`linux` → `primary`, `wsl` → `primary-wsl`, a second host →
   `secondary`), all backed by
   the control-plane project's binstub. Local envs resolve to loopback; remote
   to SSH.

   ```yaml
   # machines.yaml
   control_plane:
     project: dotfiles
   machines:
     host-primary:
       display_name: primary
       role: development
       description: General-purpose development host.
       capabilities: [local builds, integration tests]
       ssh:
         ready: true
         environments:
           - { name: windows, alias: host-primary, shell: pwsh }
           - { name: wsl, alias: host-primary-wsl, shell: bash }
   ```

2. **Each repo's `.agent-worktrees/related.yaml`** → a `<repo>@<machine>` agent
   for every **remote** machine in a related entry's `locus.machines` whose
   `delegate.via == agent-bridge`. (Local related repos are already covered by
   projects.yaml auto-discovery.)

Precedence: explicit `acp-agents.json` (deprecated) > derived > projects.yaml
auto-discovered. Names collide-safely; explicit/derived win over auto-discovered.
Derived agents also advertise stable, case-insensitive SSH aliases. When
overlapping topology profiles contribute the same alias, the resolver reports a
warning while preserving exact canonical names; alias overlap does not
invalidate either profile.

## acp-agents.json Format (deprecated)

> **Deprecated.** Prefer the derived roster above. `acp-agents.json` is still
> honored if a profile's `agents_config` points at one (explicit entries win),
> but it is no longer required or auto-created.

`acp-agents.json` defines the agents available across your machines as a
**dict keyed by agent name**. Each agent maps to a machine from
`machines.yaml` (or runs locally with no `host`).

```json
{
  "workstation-wsl": {
    "host": "my-workstation",
    "ssh_environment": "wsl",
    "copilot_args": ["--allow-all"],
    "project": "my-project",
    "display_name": "Workstation (WSL)",
    "description": "Dev workstation WSL agent"
  },
  "build-server": {
    "host": "build-server",
    "ssh_user": "deploy",
    "copilot_args": ["--allow-all"],
    "display_name": "Build Server",
    "description": "CI/CD build agent"
  }
}
```

### Agent Fields

| Field | Required | Description |
|-------|----------|-------------|
| `host` | No | Machine key from `machines.yaml`. **Omit for local agents.** |
| `ssh_user` | No | Legacy user metadata; profile-backed connections use the SSH profile's user |
| `ssh_environment` | No | Which SSH environment to use (e.g., `wsl`, `windows`, `linux`) |
| `cwd` | No | Working directory on the remote machine |
| `copilot_path` | No | Path to the `copilot` binary (default: `copilot` on PATH) |
| `copilot_args` | No | Extra args for `copilot` (e.g., `["--allow-all"]`). Bridge adds `--allow-all` itself for auto-approved launches (start, resume, recreate, capture and retained-metadata recovery) unless `--allow-all`, `--yolo` or `--allow-all-tools` is already present as an option; it is inserted in option position, ahead of any `--` tail. The added flag is launch-only and never persisted, so sessions with a manual permission callback, recovery operation or held permission keep the prompt path. CodeSpace launches run their configured `acp_command` and do not receive `copilot_args`. |
| `managed` | No | If `true`, agent is non-spawnable (external lifecycle) |
| `spawnable_as_target` | No | If `false`, hide this entry from `agent-bridge agents` / `agent-show`; it remains a registry-only **spawn profile** (for example a worktree-bound charter) rather than a first-class direct target. Defaults off automatically for entries that set `project` and opt out of `worktree_discovery`. |
| `description` | No | Human-readable description |
| `display_name` | No | Display name (defaults to the agent key) |
| `env` | No | Environment variables to set: `{"KEY": "value"}` |
| `project` | No | agent-worktrees project name (binstub) for remote spawning |

`agent-bridge agents` and the default `agent-show <name>` surface only
**addressable first-class targets**. A worktree-bound charter profile can stay
in the registry (so a worktree's `bound_agent` still resolves) while opting out
of those public listings.

### Local vs SSH Agents

Agent-bridge decides transport based on the `host` field:

- **`host` omitted or `null`** -- **local agent**, spawned as a
  subprocess on the current machine. No SSH, no machine topology needed.
- **`host` set** -- **SSH agent**, spawned on the named machine via SSH.
  The machine must exist in `machines.yaml` with `ssh.ready: true`.

### Agent Names

Agent names (the dict keys) are used in CLI commands:

```bash
agent-bridge send workstation-wsl "Check disk space"
agent-bridge send build-server "Run the test suite"
```

### File Locations

`config adopt` no longer searches for `acp-agents.json`. To use this deprecated
override, pass it explicitly:

```bash
agent-bridge config adopt --repo /path/to/repo --profile my-project \
  --agents-config /path/to/acp-agents.json
```

---

## Local Agents -- Same-Machine Communication

The simplest and most useful agent-bridge capability requires **no SSH
at all**: communicating with another Copilot CLI session on the same
machine. This is the default setup for any machine running agent-bridge.

### Why Local Agents?

- **Cross-worktree collaboration** -- ask an agent in another worktree
  to run tests, check status, or make changes while you keep working
- **Parallel work** -- delegate a sub-task to a local agent that runs
  independently in its own session
- **No SSH config needed** -- local agents spawn directly as subprocesses

### Defining a Local Agent

Omit the `host` field in `acp-agents.json`:

```json
{
  "local": {
    "copilot_args": ["--allow-all"],
    "project": "my-project",
    "display_name": "Local Agent",
    "description": "Copilot CLI on this machine"
  }
}
```

With `project` set, agent-bridge uses the project's binstub to launch
the session, which automatically picks a worktree and applies the
project's setup script.

### Using Local Agents

```bash
# Start a local agent session
agent-bridge send local "Set up the test database and run migrations"

# Check on it
agent-bridge sessions

# Send a follow-up
agent-bridge send <session-id> "Now run the full test suite"

# Stop the process when idle; the conversation stays resumable
agent-bridge stop <session-id>
```

Conclude a session with `end` only during worktree finalization or an explicit
successor handoff; see [stop and resume](session-stop-and-resume.md).

### Minimal Setup (Local-Only)

For a machine that only needs same-machine agents, `machines.yaml` can be absent.
Create an `acp-agents.json` and point a profile's `agents_config` at it:

```json
{
  "local": {
    "copilot_args": ["--allow-all"],
    "project": "my-project",
    "description": "Local Copilot CLI agent"
  }
}
```

No `machines.yaml` or SSH config is needed; the profile exists only to name the
explicit agent file.

```yaml
# ~/.agent-bridge/config.yaml
topologies:
  local-only:
    agents_config: /home/user/agents/acp-agents.json
```

---

## Topology Profiles

Profiles live in `~/.agent-bridge/config.yaml` under the `topologies` key:

```yaml
port: 0               # dynamic by default: OS-assigned ephemeral, advertised via active.json (set a positive port only to pin)
bind: 127.0.0.1
log_level: info

topologies:
  my-project:
    machines_yaml: /home/user/src/my-project/machines.yaml
    agents_config: /home/user/src/my-project/tools/mcp/acp-agents.json

  another-project:
    machines_yaml: /home/user/src/other/machines.yaml
    agents_config: /home/user/src/other/acp-agents.json
```

### Path Conventions

- Use **forward slashes** on all platforms (including Windows) for config
  portability
- Paths are resolved relative to the config file location
- Tilde (`~`) expansion is supported

### Managing Profiles

```bash
# Add/update a profile
agent-bridge config adopt --repo /path/to/repo --profile my-project

# With explicit file paths
agent-bridge config adopt \
  --repo /path/to/repo \
  --profile my-project \
  --machines-yaml /custom/machines.yaml \
  --agents-config /custom/agents.json

# Remove a profile
agent-bridge config remove my-project

# Show all profiles
agent-bridge config show

# Validate file paths and structure
agent-bridge config validate
```

---

## Relationship to Agent-Worktrees

Both plugins consume `machines.yaml` but for different purposes:

| Aspect | agent-worktrees | agent-bridge |
|--------|----------------|-------------|
| **Reads** | `machines.yaml` | `machines.yaml`; optional explicit deprecated `agents_config`; local repo registry/projects data when available |
| **Uses for** | Terminal profiles, SSH session targets | Agent spawning, SSH transport |
| **Config location** | `~/.{project}/config.yaml` | `~/.agent-bridge/config.yaml` |
| **When configured** | During repo adoption (`register`) | During topology adoption (`config adopt`) |
| **Schema strictness** | `machines:` key required (error if missing) | `machines:` key optional (empty if missing) |
| **Extra fields** | -- | `ssh.ip` (optional, reference only) |

The schema is identical -- both read the same `machines:` structure with
`display_name`, `environment`, `role`, `description`, `capabilities`,
`ssh.ready`, and
`ssh.environments[].{name, alias, port, user, shell}`. The only
differences are strictness (agent-worktrees errors on missing `machines:`
key; agent-bridge tolerates it) and one optional field (`ssh.ip`).

The `agent-worktrees:copilot-extensions-setup` skill can handle both when you want an
agent-worktrees-backed harness, but agent-bridge does not require that flow.

---

## Creating machines.yaml from Scratch

If your project doesn't have a `machines.yaml` yet, create one in your
repo root.

### Minimal (single Linux machine)

```yaml
machines:
  my-server:
    display_name: My Server
    ssh:
      ready: true
      environments:
        - name: linux
          alias: my-server
          shell: bash
```

### Windows + WSL dual-environment

```yaml
machines:
  dev-workstation:
    display_name: Dev Workstation
    environment: "Windows 11"
    role: development
    description: Interactive host for day-to-day development.
    capabilities: [local builds, integration tests]
    ssh:
      ready: true
      environments:
        - name: windows
          alias: dev-ws
          port: 2222
          user: jsmith
          shell: pwsh
        - name: wsl
          alias: dev-ws-wsl
          port: 22
          user: jsmith
          shell: bash
```

If you need explicit legacy agents in addition to the derived roster, create an
`acp-agents.json` and pass it with `--agents-config` (note: dict format, not
array):

```json
{
  "local": {
    "copilot_args": ["--allow-all"],
    "project": "my-project",
    "description": "Local agent on this machine"
  },
  "dev-wsl": {
    "host": "dev-workstation",
    "ssh_environment": "wsl",
    "copilot_args": ["--allow-all"],
    "project": "my-project",
    "display_name": "Dev Workstation (WSL)",
    "description": "WSL agent on dev workstation"
  }
}
```

### Adopt into agent-bridge

```bash
agent-bridge config adopt --repo /path/to/repo --profile my-infra
# optional deprecated explicit override:
# agent-bridge config adopt --repo /path/to/repo --profile my-infra --agents-config /path/to/acp-agents.json
agent-bridge config validate
agent-bridge machines
agent-bridge agents
```

---

## Troubleshooting

### "No machines found"

- Check `agent-bridge config show` for the topology profile paths
- Verify the files exist at those paths
- Run `agent-bridge config validate` for detailed diagnostics

### "Agent not found"

- Run `agent-bridge agents` to see available agents
- Use `agent-bridge agents --all-projects` when comparing multiple profiles
- Invalid profiles are printed after any valid partial roster and make the
  listing command exit non-zero; run `agent-bridge config validate` for the
  stored path and re-adopt from a stable repo anchor
- For derived agents, check `control_plane.project`, related repo entries, and
  the local repo registry/projects data that feed the roster
- For a deprecated explicit override, check that the agent's `host` in
  `acp-agents.json` matches a machine key in `machines.yaml`
- Local agents (no `host`) don't need a `machines.yaml` entry

### SSH connection failures

- Verify SSH aliases work directly: `ssh <alias> echo ok`
- Check `agent-bridge machines` for SSH readiness status
- Ensure SSH keys are configured for passwordless auth
- Only machines with `ssh.ready: true` can host SSH agents

### Config changes not taking effect

Restart agent-bridge after modifying config:

```bash
agent-bridge service restart
```

`service restart` always performs the same zero-downtime cutover
(spawn passive -> health-gate -> flip -> drain -> retire) that
`agent-bridge deploy` uses -- **never** `systemctl --user restart
agent-bridge.service` directly, on any platform. The unit's own restart is a
raw stop-then-start with no health gate and no coordinated cutover: existing
sessions may still reattach after (the shutdown path detaches for
background recovery, and `KillMode=process` on Linux lets a Session Host
outlive the frontend), but callers see an uncoordinated gap instead of the
`service restart`/`deploy` cutover's health-gated, zero-downtime handoff.
