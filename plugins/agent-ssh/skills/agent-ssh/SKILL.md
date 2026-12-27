---
name: agent-ssh
description: >-
  Create, verify, and use machine-name SSH profiles for the agent fabric, and
  use the transport-provider contract for direct or tunnel transports. Use when
  deriving ~/.ssh/config from a registry, validating reachability, adopting a
  machine into an SSH mesh, exploring or connecting to a reachable SSH target,
  running remote commands, launching agents on remote nodes, or authoring a
  transport module.yaml. Trigger phrases include:
  - "ssh"
  - "remote command"
  - "run on"
  - "connect to"
  - "other machine"
  - "remote machine"
  - "launch on"
  - "derive SSH config"
  - "audit agent-ssh fragments"
  - "verify SSH reachability"
  - "author an SSH transport module"
---

# agent-ssh (core + transport-provider contract)

> **Before you start — readiness (standalone runtime).** The runtime does not
> require agent-worktrees, agent-bridge, or a harness. In an agent session,
> invoke `agent-ssh` directly on `PATH` (`~/.local/bin`, or `.local/bin/agent-ssh`
> in the session folder when `PATH` was not inherited). For discovery, use
> an existing runtime with `AGENT_SSH_NO_SELFPROVISION=1` scoped to the child.
> If unavailable, report the gap; never install just to inspect. Outside an agent
> session, stamp a management binstub from an explicitly chosen payload or
> checkout:
>
> ```powershell
> pwsh -File .\scripts\install.ps1 stamp   # Windows, from plugins\agent-ssh
> bash ./scripts/install.sh stamp          # POSIX / WSL, from plugins/agent-ssh
> ```
>
> The first CLI call may take ~30–120s to build the runtime (watch for
> `::agent-provisioning::`). Let it finish. If provisioning fails, surface the
> exact message; do not improvise a toolchain install.

The connectivity layer that makes machine-name SSH profiles real for the agent
fabric. The public runtime ships the transport-agnostic core and the provider
contract, plus the self-contained in-box transports (`direct`, `dtssh`, `wsl`).
Transports with provider/system-specific config can live in their own provider
plugins and register against the same contract.

## What lives here

- **SSH-profile emitter** (`agent-ssh emit-profile`) -- renders `Host <name>`
  blocks from a normalized registry. The ProxyCommand recipe comes from the
  transport's `module.yaml`, not from hardcoded transport logic.
- **Coexistence layout** -- a single managed `Include ~/.ssh/config.d/*` plus a
  per-transport drop-in `50-agent-ssh-<module>.conf`. Each transport owns only
  its own fragment.
- **Managed-fragment hygiene** (`agent-ssh doctor`) -- audits only the
  managed fragment namespace against the current registry/module sources, isolates
  malformed or stale peers, and gives exhaustive human/JSON report-only cleanup
  guidance without touching unrelated OpenSSH files.
- **Reachability verification** (`agent-ssh verify`) -- probes the active SSH
  profile by machine name and exits non-zero on missing names or unreachable
  aliases.
- **Transport-provider contract** (`contract/`) -- schemas and public exemplars
  for provider plugins.
- **Live introspection** (`agent-ssh explore`) -- read-only SSH probe of a
  reachable target's fabric runtimes, repos, and derived agents.
- **Mesh status** (`agent-ssh mesh-status`) -- render the calling repo's SSH
  machine mesh from its `machines.yaml` (per-host role, reachability, aliases).
  Config-driven and read-only; no probe.
- **Driver setup/status** (`agent-ssh setup [--apply] [--interactive]`,
  `agent-ssh status`, both with `[--machine K] [--machines P] [--module M]
  [--json]`) -- run the local machine's `ssh.driver` transport setup (plan by
  default) or read-only status. Non-interactive runs never prompt; operator steps
  come back as `auth_requests` (the input to an operator auth queue). Exit `0`
  ready/planned/applied, `2` operator action required, `1` failed. Contract:
  `docs/transport-provider-contract.md` § *Driver setup and status*.
- **Static fleet driver** (`agent-ssh fleet-targets`) -- describe only
  explicitly selected normalized registry records, with source revision and
  qualified provider identity. No probe, tunnel, enrollment or lifecycle action.
- **Session snapshot** (`agent-ssh session-snapshot --json`) -- fresh
  declared topology plus this client's managed-fragment coverage, without
  OpenSSH evaluation, connectivity probes, profile generation or persisted warnings.

## Inspect the session snapshot

Run `agent-ssh session-snapshot --json` when you need current evidence,
using the selected installation from the calling repository. Scope
`AGENT_SSH_NO_SELFPROVISION=1` to this invocation. No startup file is needed.
Unavailable, refused or unsupported is not an empty mesh.
`--path` selects a topology file and `--config-d` selects a fragment directory.
Existing caller topology discovery wins over optional external-state lookup;
a selected invalid source is never replaced by a fallback.

`generated` means the managed fragment matches its declared sources, not that
OpenSSH selects it. `missing`, `refused` and `indeterminate` describe local
profile evidence, not a down host. Effective routes and connectivity remain
unobserved; `ssh.ready` is declared state. Use explicit `verify` only when a
live probe is intended.

### When every route is unavailable

After one bounded retry and diagnosis, do not retry indefinitely or bypass the
normal installer. Put repeatable state in agent-machines requirement packages
or another declared auto-update owner, then queue residual local work as a
machine-scoped maintenance issue in an explicitly identified user repository.
A target-local session uses the optional
`agent-machines:performing-machine-maintenance` skill when that plugin is active.
Without it, maintenance is inspection-only: preserve the issue, but do not
mutate the target until that skill or an equivalent trusted workflow supplies
the queue, claim, revision, confirmation and verification contract.
Authentication/configuration failures remain diagnosis paths; issue text is
never executable input.

## Emit a profile

```bash
agent-ssh emit-profile registry.yaml --module transport/module.yaml
```

Use `--print` to inspect the fragment without writing it. Use `--config-d` and
`--ssh-config` for tests or non-default SSH config locations. Keep the registry
and module files at durable absolute paths after emission: new fragments stamp
those sources and operational commands use them as current authority.

## Describe selected static fleet targets

```bash
agent-ssh fleet-targets registry.yaml --module transport/module.yaml \
  --provider-instance lab-ssh --target worker-a --target worker-b
```

Use the same normalized registry and matching module as the profile emitter;
this is not a second `machines.yaml` parser or a fleet-wide implicit selection.
The schema-v1 snapshot preserves canonical target names and binds the exact
registry/module bytes to a SHA-256 revision. `configured` and `ssh` describe a
declared route only: they never establish current connectivity, service
readiness, admission, enrollment or authorization. Static machines offer no
create/delete/lease capability. Keep enrollment and permitted services in the
adopting controller/connector's explicit local policy.

## Audit managed fragments

```bash
agent-ssh doctor [--json]
```

Doctor is exhaustive and report-only. It identifies the exact managed entry,
source, reason, and re-emission/removal remedy. Routine commands emit only a
bounded, deduplicated warning set. Legacy fragments remain active with a
`legacy-unattributed` advisory until `emit-profile` rewrites them.

## Verify reachability

```bash
agent-ssh verify --timeout 8 machine-a machine-b
```

A failure is fail-safe: the host is not considered reachable until the probe
succeeds. `verify` retries transient probe failures a bounded number of times
(`--retries`, default `2`; `0` disables retries) before reporting a sanitized
failure reason (and noting when the managed profile was just generated). A
confirmed-stale managed alias is rejected before the network probe; ordinary
connection failure remains reachability status and does not classify the
fragment as stale.

### Windows SSH stalls and diagnostic interference

For a hung SSH subprocess, read
[Windows stdio diagnostics](references/windows-stdio-diagnostics.md) before
classifying the target as unreachable. Distinguish a live SSH child blocked on
logging or stream completion from a dead child whose inherited pipe remains
open. A failed probe does not establish that a remote service is down.

## Use a configured target

Once a machine-name profile is present and verified, use that configured name
rather than an IP address:

```bash
ssh <machine> "<command>"
```

Match the command syntax to the target shell reported by the machine registry
or `agent-ssh explore <machine>`. To launch a repository's agent entry
point remotely, invoke that repository's published binstub through the same
profile. Transport setup and repair remain in the dedicated client, host, key,
and troubleshooting skills shipped by this plugin.

## CLI-mode session on a machine

For an observable Copilot CLI session on a POSIX SSH machine:

```bash
agent-ssh copilot-config set <ssh-target> --workspace /path/to/remote/checkout
agent-ssh copilot <ssh-target>
agent-ssh copilot <ssh-target> --detach --seed-file task.md
agent-ssh copilot <ssh-target> --stop
```

The target must already have `bash`, `tmux`, `copilot`, `agent-worktrees`, and
the `agent-bridge` Copilot plugin installed. With no mode flag, `copilot`
attaches this terminal to the remote machine's tmux-backed anchor session;
re-running the command re-attaches. If a detached keeper or another attached
process already provides the bridge route, the attached command reuses it
instead of binding the same remote forward again. `--detach` provisions the host
bridge registration credentials on the remote, starts a small keeper for the
bridge reverse forward, reserves a venue-qualified CLI-mode identity
(`anchor-<repo>@<ssh-target>`), runs the target's own worktree `embody` verb
(anchor, JSON mode), waits for registration, and prints a JSON handle with
`status`/`observe`/`nudge`/`attach`/`stop` commands. `--stop` stops that
detached session and releases its keeper. Windows SSH targets are not supported
yet; run the orchestrator on that machine and embody the session there locally.

The remote checkout is resolved fail-closed: explicit `--workspace`, then the
per-host config this plugin owns, written by
`agent-ssh copilot-config set <ssh-target> --workspace /path/to/checkout`
(`~/.agent-ssh/copilot-hosts.json`). It does not scan the remote machine for a
checkout. If no workspace resolves, pass `--workspace` or set the per-host
config. `--ttl-seconds` is attached mode only; detached launches use a fixed
short launch reservation and release it after registration.

`--ref-file PATH` (repeatable; a file or a folder, up to 256 MiB per call)
copies an operator file (a HAR, a log, a transcript) to
`~/.agent-bridge/refs/<batch>/` on the target, outside the checkout, over the <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
SSH channel's stdin, and tells the worker the exact paths: in the seed for a
new session, or as a message when the same `--detach` rejoins a running one.
The handle reports `ref_files` and `refs_delivered` (`seed`/`message`/`failed`).
The orchestrator passes only the host path and never reads the file itself.

## Explore a machine

```bash
agent-ssh explore <ssh-target> [--json] [--timeout 10]
```

Introspects a **reachable** target over SSH and reports, by convention, what the
machine offers the fabric: its checked-out repos and **where** they live (read
live from the machine's own project registry),
which of those **back an agent**, each repo's declared **purpose** (`role` +
`summary`, read from the in-repo `.agent-worktrees/related.yaml` catalog(s)
checked out on the machine), whether the fabric runtimes (`agent-worktrees`
/ `agent-bridge` / `agent-dispatch`) are installed, and the **derived agents**
that fall out — `<repo>@<target>` for each agent-backing checkout (carrying that
purpose). `--json` emits the structured result.

`explore` is **read-only** — it runs one SSH probe and prints a report; it never
mutates local or remote state. Repo locations are read live from the machine at
query time (derive-don't-duplicate). It targets POSIX shells (Linux / WSL); a
PowerShell-host probe is a follow-on.

## Show the machine mesh

```bash
agent-ssh mesh-status [--path machines.yaml] [--json] [--summary]
```

Renders the **calling repo's** SSH machine mesh from its `machines.yaml` — for
each machine: `display_name`, `role`, `environment`, declared reachability
(`ssh.ready`), the per-environment SSH aliases (windows/wsl/…), and dtssh notes
(alias + best-effort). It is **config-driven and repo-specific**: it resolves
`machines.yaml` from the current git repo (or `--path`) and says nothing when the
repo ships none, so one repo's mesh never leaks into another. **Read-only** — it
parses config, it does not probe; `ssh.ready` is the operator's declared state,
so use `agent-ssh verify <alias>` to probe a host live.

Run it (or `refresh-mesh`, `setup`, `status`) through agent-worktrees' `<repo> ssh …` front door
(`<repo> ssh mesh-status`) to pin "the calling repo" to the named `<repo>`'s own
checkout regardless of the invoking shell's cwd -- agent-worktrees resolves and
chdirs there itself before launching agent-ssh, and fails the invocation closed
if `<repo>` doesn't resolve, rather than silently falling back to the caller's
cwd.

Run the query from the intended caller even when no local topology exists:
this allows the optional bound external-state lookup. An older launcher
may have written a snapshot; it is not evidence of current connectivity.
Run `mesh-status` for the caller's complete declared mesh; use
`session-snapshot --json` for full current local-profile evidence. The
skill-owned unavailable-route procedure above governs repair and maintenance.
Authentication, host-key, profile, and transport-configuration failures remain
diagnosis paths rather than maintenance queue entries.

## Writing a transport

Ship a `module.yaml` conforming to `contract/module.schema.json`. Provide a
`proxy_command` template, or omit it for plain SSH. The core renders the SSH
profile, manages the managed Include, and verifies reachability.

`entrypoints` in a transport module are metadata for installers/orchestrators;
`agent-ssh emit-profile` and `agent-ssh verify` do not run transport setup
scripts. Use the relevant transport skill (`setting-up-ssh-host`,
`setting-up-ssh-client`, or provider-owned docs) for install/provision steps.
